"""Cell-aware live entry-evidence policy (v1).

Replaces the coarse ``live_evidence_asset_{yes,no}`` vetoes with a deterministic
asset x side x price-bucket x TTE-bucket cell evaluation:

- The evidence artifact (``data/live_entry_evidence.json`` v2, rebuilt by
  ``decision_audit_ledger`` on every settlement) stores time-decayed,
  per-ticker-normalized win/loss aggregates at the finest cell grain.
- ``evaluate`` walks a fixed hierarchy (exact cell -> pooled parents ->
  side -> global), fits a Beta-binomial posterior whose prior is the nearest
  adequately-sampled ancestor (partial pooling), and converts the posterior
  10% lower credible bound into a fee-adjusted net-EV check against the
  *current* executable price.
- A dense, matched, recently-confirmed toxic cell stays a hard block;
  sparse cells never hard-block, they add an uncertainty uplift to the
  required margin and flag the bounded escape lane.

The gate is evidence-as-reserve, not evidence-as-ban: a pooled asset-side
cohort losing at ~61c cannot veto the same side at 24c, because the LCB is
scored at the candidate's own executable price.
"""
from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

try:  # posterior quantile; falls back to a Wilson-style approximation
    from scipy.special import betaincinv as _betaincinv
except Exception:  # pragma: no cover - scipy is installed in prod/test envs
    _betaincinv = None

try:  # compatibility fallback for scipy versions without special.betaincinv
    from scipy.stats import beta as _beta_dist
except Exception:  # pragma: no cover - scipy is installed in prod/test envs
    _beta_dist = None


EVIDENCE_POLICY_VERSION = "cell_aware_v1"

# ---------------------------------------------------------------------------
# Configuration (env-tunable; deterministic defaults)
# ---------------------------------------------------------------------------

def _env_flag(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def enabled() -> bool:
    """Master switch for the cell-aware policy (artifact v2 required)."""
    return _env_flag("MERID_EVIDENCE_CELL_POLICY", True)


def halflife_days() -> float:
    return _env_float("MERID_EVIDENCE_HALFLIFE_DAYS", 7.0)


def lcb_quantile() -> float:
    return _env_float("MERID_EVIDENCE_LCB_Q", 0.10)


def min_cell_neff() -> float:
    """Effective independent samples for a level to be *usable*."""
    return _env_float("MERID_EVIDENCE_MIN_CELL_NEFF", 8.0)


def min_parent_neff() -> float:
    return _env_float("MERID_EVIDENCE_MIN_PARENT_NEFF", 8.0)


def kappa_cap() -> float:
    """Max prior pseudo-count inherited from the parent level."""
    return _env_float("MERID_EVIDENCE_KAPPA_CAP", 30.0)


def sparse_full_neff() -> float:
    """At/above this effective n the sparse-uncertainty uplift reaches zero."""
    return _env_float("MERID_EVIDENCE_SPARSE_FULL_NEFF", 50.0)


def sparse_uplift_max_c() -> float:
    """Extra required evidence-margin (cents) for a fully sparse cell."""
    return _env_float("MERID_EVIDENCE_SPARSE_UPLIFT_C", 2.0)


def hard_min_neff() -> float:
    """Minimum effective n for a matched cell to hard-block."""
    return _env_float("MERID_EVIDENCE_HARD_MIN_NEFF", 50.0)


def hard_ev_floor_c() -> float:
    """LCB net EV (at the cohort's own entry prices) below this => toxic."""
    return _env_float("MERID_EVIDENCE_HARD_EV_C", 5.0)


def hard_sparse_min_neff() -> float:
    """Mid-tier hard block: minimum effective n for a matched cell to
    hard-block on the *severe* toxicity floor.

    2026-10-09 repair: n_eff is a market-normalized decayed count bounded by
    the number of distinct settled markets per cell; under current occupancy
    ``hard_min_neff`` (50) is unreachable even pooled to asset|side, which
    made the toxic-cell protection inert.  Rather than lowering the 50 bar,
    sparse cohorts may still hard-block — but only at a much deeper
    demonstrated-loss floor (``hard_sparse_ev_floor_c``).  Shallow adverse
    cells keep failing via the margin path (CELL_EVIDENCE_INSUFFICIENT /
    soft-penalty / challenge), unchanged.
    """
    return _env_float("MERID_EVIDENCE_HARD_SPARSE_MIN_NEFF", 8.0)


def hard_sparse_ev_floor_c() -> float:
    """Severe LCB net-EV floor required to hard-block a sparse matched cell."""
    return _env_float("MERID_EVIDENCE_HARD_SPARSE_EV_C", 10.0)


def hard_sparse_tier_enabled() -> bool:
    """``MERID_EVIDENCE_HARD_SPARSE_TIER`` gates the sparse-severe hard-block
    tier (n_eff>=8 & LCB-EV<-10c).  It is a POLICY change, not a bug fix —
    kept separately attributable and default-off until validated against
    known histories (see AUDIT_2026_10_09_SUSPENSION_PROBATION.md §7)."""
    return _env_flag("MERID_EVIDENCE_HARD_SPARSE_TIER", False)


def hard_block_mode() -> str:
    """``veto`` (default): a matched toxic cell returns MATCHING_TOXIC_CELL /
    allowed=False — the last outright ban in the policy.

    ``challenge``: evidence-as-reserve applied to toxic cells too — the
    verdict still computes and stays in telemetry (``matching_hard_block``,
    ``hard_block_level``, ``hard_block_ev_cents``), but instead of a veto the
    cell admits a bounded trial when the *model's own* net edge clears
    ``margin + max sparse uplift + hard_challenge_extra_c``, routed through
    the shared escape lane (post-only, daily cap, microstructure vetoes).
    A toxic cell the model cannot out-edge stays blocked — evidence prevents
    weak entries, not opposed ones.  This also fixes the self-fulfilling
    veto: a blocked cell could never collect fresh outcomes to overturn a
    stale prior; challenge trials regenerate the cell's own evidence.
    """
    return os.environ.get(
        "MERID_EVIDENCE_HARD_BLOCK_MODE", "veto"
    ).strip().lower()


def hard_challenge_extra_c() -> float:
    """Extra model-edge margin (cents) demanded of a toxic-cell challenge —
    on top of margin + the max sparse-uncertainty uplift."""
    return _env_float("MERID_EVIDENCE_HARD_CHALLENGE_EXTRA_C", 2.0)


def evidence_stale_s() -> float:
    """Artifact older than this cannot hard-block; uplift is maxed.

    Also gates the adaptive CHALLENGE_ELIGIBLE / SOFT_PENALTY tiers inside
    ``evaluate()`` — past this age every sparse cell falls straight to
    *_INSUFFICIENT.  2026-10-22: the prior 1h default was shorter than the
    artifact's own data window (``MERID_LIVE_EVIDENCE_WINDOW_HOURS=4``) and
    far below the real refresh cadence on the production DB, so the
    release-tier was dead for most of every session.  Default now 8h to
    match a stale-but-usable artifact lifecycle; the health tiers still
    bound the outer horizon and hard blocks remain post-epoch-only.
    """
    return _env_float("MERID_EVIDENCE_STALE_S", 28800.0)


def escape_lane_enabled() -> bool:
    """When off, sparse-cell passes are denied outright (fail closed)."""
    return _env_flag("MERID_EVIDENCE_ESCAPE_LANE", True)


def evidence_epoch_ts() -> float:
    """Hard-block evidence epoch boundary (unix ts).

    Only outcomes settled at/after this timestamp count toward a toxic-cell
    hard block.  Pre-epoch outcomes remain in the artifact and still feed
    parent priors and the soft margin/challenge paths — they just cannot
    *sustain* a hard block on their own.  Bump the epoch after a decision-
    layer code change so blocks must re-prove themselves on current-code
    counterfactuals instead of vetoing forever on stale-regime evidence.
    ``0`` disables epoch filtering (all rows count).
    """
    return _env_float("MERID_EVIDENCE_EPOCH_TS", 0.0)


def rehab_probe_enabled() -> bool:
    """Guaranteed-exploration arm for toxic cells (half-open recovery).

    Safe-exploration counterpart to the hard block: a cell stays blocked,
    but once per ``rehab_probe_interval_s`` the model may place ONE bounded
    escape-lane probe when its own net edge clears the normal evidence
    margin (not the elevated challenge reserve).  Real fills are the only
    evidence that can measure current-code execution quality; veto
    counterfactuals only measure settlement outcomes at the vetoed price.
    """
    return _env_flag("MERID_EVIDENCE_REHAB_PROBE", True)


def rehab_probe_interval_s() -> float:
    """Per-cell cooldown between toxic-cell rehabilitation probes."""
    return _env_float("MERID_EVIDENCE_REHAB_PROBE_S", 21600.0)


def rehab_state_path() -> str:
    return os.environ.get(
        "MERID_EVIDENCE_REHAB_STATE_PATH", "data/evidence_rehab_probes.json"
    )


def escape_daily_max() -> int:
    """Per-day cap on escape-lane order submissions (post-only canary)."""
    return _env_int("MERID_EVIDENCE_ESCAPE_DAILY_MAX", 12)


def escape_state_path() -> str:
    return os.environ.get(
        "MERID_EVIDENCE_ESCAPE_STATE_PATH", "data/evidence_escape_fills.json"
    )


def adaptive_states_enabled() -> bool:
    """Intermediate states between hard reject and free pass.

    When on, a matched-but-insufficient cell no longer permanently blocks:
    recent matched outcomes that contradict the stale posterior admit a
    bounded ``CHALLENGE_ELIGIBLE`` trial; absent contradiction the candidate
    must clear an elevated ``SOFT_PENALTY`` model-edge reserve.  Toxic dense
    cells (MATCHING_TOXIC_CELL) remain a hard block either way.
    """
    return _env_flag("MERID_EVIDENCE_ADAPTIVE_STATES", True)


def challenge_min_recent_n() -> int:
    """Min recent matched observations for a 'prior is stale' challenge."""
    return _env_int("MERID_EVIDENCE_CHALLENGE_MIN_RECENT_N", 3)


def soft_penalty_extra_c(side: Optional[str] = None) -> float:
    """Extra model-edge margin (cents) for SOFT_PENALTY admission.

    2026-11-30: per-side override ``MERID_EVIDENCE_SOFT_PENALTY_C_{YES,NO}``.
    The insufficient-evidence cohort is strongly asymmetric — over the
    2026-11-29/30 window, econ-PASS candidates blocked here settled
    NO-side +10.28c/ct (n=56) vs YES-side -10.43c/ct (n=46).  The NO bound
    can be relaxed independently (bounded escape-lane probes still apply);
    YES keeps the shared floor.  Unset side falls back to the shared env.
    """
    _sl = str(side or "").strip().lower()
    if _sl in ("yes", "no"):
        _v = os.environ.get(f"MERID_EVIDENCE_SOFT_PENALTY_C_{_sl.upper()}")
        if _v is not None:
            try:
                return float(_v)
            except (TypeError, ValueError):
                pass
    return _env_float("MERID_EVIDENCE_SOFT_PENALTY_C", 4.0)


# ---------------------------------------------------------------------------
# Calibration-gap reserve (2026-10-15)
# ---------------------------------------------------------------------------

def calibration_gap_enabled() -> bool:
    """Charge the measured per-asset calibration error into the edge reserve.

    The artifact's ``calibration_monitor`` block carries per-asset decile
    bins of (mean calibrated_p, realized win-rate) measured on the merged
    fill + veto cohort.  A positive ``mean_p - wr`` gap is demonstrated
    overconfidence at exactly the probability the model is quoting — the
    honest replacement for heuristic ``model_risk_reserve`` bumps.
    """
    return _env_flag("MERID_CALIBRATION_GAP_RESERVE", True)


def calibration_gap_min_bin_n() -> int:
    return _env_int("MERID_CALIBRATION_GAP_MIN_BIN_N", 30)


def calibration_gap_max() -> float:
    return _env_float("MERID_CALIBRATION_GAP_MAX", 0.15)


def calibration_gap_pool_prior_k() -> float:
    """Empirical-Bayes prior mass shrinking a sparse regional pool toward
    zero gap.  A region whose populated bins total far less than k samples
    yields a charge near zero; a well-sampled region converges to its
    measured n-weighted gap."""
    return _env_float("MERID_CALIBRATION_GAP_POOL_PRIOR_K", 20.0)


def calibration_gap_frac(
    evidence: Optional[Dict[str, Any]],
    asset: str,
    p_selected: Optional[float],
) -> float:
    """Measured overconfidence (probability fraction) for this asset at the
    calibrated-probability decile containing ``p_selected``.

    Positive only: an underconfident bin does not manufacture edge, it is
    just uncharged.  A missing monitor block or missing probability charges
    nothing.

    Sparse/absent bins fall back to the n-weighted pooled gap of populated
    bins *in the same region* — favorite deciles (>=7) vs non-favorite
    deciles (<7) — rather than the asset-wide ``mean_bias``.  The monitor's
    measured overconfidence on BTC/ETH/DOGE is concentrated in the favorite
    region (claimed ~0.9, settled 0.5-0.6): pooling that bias into
    unmeasured mid-range quotes charged a measured favorite-region failure
    to candidates the cohort never covered.  The pooled gap is shrunk
    toward zero by ``calibration_gap_pool_prior_k`` so thin regional
    evidence charges proportionally less.  A region with no populated
    bins still falls back to ``mean_bias`` so a systematically
    overconfident asset pays a charge where nothing regional is measured.
    """
    if not calibration_gap_enabled() or p_selected is None:
        return 0.0
    mon = (evidence or {}).get("calibration_monitor")
    if not isinstance(mon, dict):
        return 0.0
    rec = mon.get(str(asset).upper())
    if not isinstance(rec, dict):
        return 0.0
    bins = rec.get("bins")
    if not isinstance(bins, dict):
        return 0.0
    p = max(0.0, min(1.0, float(p_selected)))
    b = min(int(p * 10), 9)
    gap: Optional[float] = None
    min_n = calibration_gap_min_bin_n()
    rb = bins.get(str(b))
    if isinstance(rb, dict) and int(rb.get("n") or 0) >= min_n:
        gap = float(rb.get("mean_p") or 0.0) - float(rb.get("wr") or 0.0)
    else:
        fav = b >= 7
        num = 0.0
        den = 0
        for bk, br in bins.items():
            if not isinstance(br, dict):
                continue
            try:
                bi = int(bk)
            except (TypeError, ValueError):
                continue
            if (bi >= 7) != fav:
                continue
            n = int(br.get("n") or 0)
            if n <= 0:
                continue
            num += n * (float(br.get("mean_p") or 0.0) - float(br.get("wr") or 0.0))
            den += n
        if den > 0:
            # Shrunk pool mean: sparse regional evidence charges a fraction
            # of its measured gap rather than the full noisy value.
            k = calibration_gap_pool_prior_k()
            gap = num / (den + k)
        else:
            mb = rec.get("mean_bias")
            gap = float(mb) if mb is not None else 0.0
    return max(0.0, min(calibration_gap_max(), float(gap)))


# ---------------------------------------------------------------------------
# Implementation-shortfall reserve (2026-10-15)
# ---------------------------------------------------------------------------

def impl_shortfall_enabled() -> bool:
    """Charge the measured decision-price -> fill-price gap into the reserve.

    The artifact's ``implementation_shortfall.by_basis`` block carries the
    realized ``fill - decision_executable_price`` distribution per
    ``ASSET|side|basis`` cohort (positive = the fill cost more than the
    price the EV gate assumed).  The spread/slippage forecast column is a
    *model*; this is the measured truth of what execution actually cost,
    and it is not otherwise represented in the edge decomposition.
    """
    return _env_flag("MERID_IMPL_SHORTFALL_RESERVE", True)


def impl_shortfall_min_n() -> int:
    """Minimum cohort fills before its measured Q75 is trusted."""
    return _env_int("MERID_IMPL_SHORTFALL_MIN_N", 8)


def impl_shortfall_cap_cents() -> float:
    return _env_float("MERID_IMPL_SHORTFALL_CAP_CENTS", 10.0)


def impl_shortfall_prior_cents() -> float:
    """Cold-start charge when no measured cohort exists yet."""
    return _env_float("MERID_IMPL_SHORTFALL_PRIOR_CENTS", 1.0)


def _impl_shortfall_rec(
    evidence: Optional[Dict[str, Any]],
    asset: str,
    side: str,
    basis: str,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Resolve the implementation-shortfall cohort record.

    Returns ``(key, rec)`` for the first adequately-sampled record along the
    fallback chain ``ASSET|side|basis`` -> ``ASSET|*|basis`` -> ``*|*|basis``,
    or ``(None, None)`` when unmeasured.
    """
    block = (evidence or {}).get("implementation_shortfall")
    recs = (block or {}).get("by_basis")
    if not isinstance(recs, dict):
        return None, None
    a = (str(asset).upper()) or "UNKNOWN"
    s = str(side).lower()
    b = "bid" if str(basis).lower() == "bid" else "ask"
    for key in (f"{a}|{s}|{b}", f"{a}|*|{b}", f"*|*|{b}"):
        rec = recs.get(key)
        if isinstance(rec, dict) and int(rec.get("n") or 0) >= impl_shortfall_min_n():
            return key, rec
    return None, None


def measured_implementation_shortfall_cents(
    evidence: Optional[Dict[str, Any]],
    asset: str,
    side: str,
    basis: str,
) -> Optional[float]:
    """Measured Q75 decision->fill price gap, or ``None`` when unmeasured.

    Fallback order inside the artifact: ``ASSET|side|basis`` ->
    ``ASSET|*|basis`` -> ``*|*|basis``.  Sparse keys fall through rather
    than trusting a handful of fills; a wholly unmeasured cohort returns
    ``None`` so callers can choose their own cold-start behavior.
    """
    if not impl_shortfall_enabled():
        return None
    _key, rec = _impl_shortfall_rec(evidence, asset, side, basis)
    if rec is None:
        return None
    return max(
        0.0,
        min(impl_shortfall_cap_cents(), float(rec.get("q75_cents") or 0.0)),
    )


def implementation_shortfall_provenance(
    evidence: Optional[Dict[str, Any]],
    asset: str,
    side: str,
    basis: str,
) -> Dict[str, Any]:
    """Resolved cohort identity for the artifact-side impl-shortfall charge.

    ``{"key", "n", "q75_cents"}`` names the exact ``by_basis`` cohort the
    measured value came from (or ``None`` fields when unmeasured) — pure
    metadata; does not alter the charged reserve.
    """
    if not impl_shortfall_enabled():
        return {"key": None, "n": 0, "q75_cents": None}
    key, rec = _impl_shortfall_rec(evidence, asset, side, basis)
    if rec is None:
        return {"key": None, "n": 0, "q75_cents": None}
    return {
        "key": key,
        "n": int(rec.get("n") or 0),
        "q75_cents": float(rec.get("q75_cents") or 0.0),
    }


def implementation_shortfall_cents(
    evidence: Optional[Dict[str, Any]],
    asset: str,
    side: str,
    basis: str,
    *,
    fill_quality_meas: Optional[float] = None,
) -> float:
    """Charged implementation-shortfall reserve (cents) for this cohort.

    Merges the two measured sources — the audit-artifact cohort stats and,
    for bid-basis fills, the near-real-time ``fill_quality`` log — taking
    the larger measured Q75 (a cost reserve is conservative, not averaged).
    Positive-only: a cohort whose fills arrive *under* the decision price
    earns no reserve credit — the favorable tail is not bankable edge.
    Unmeasured cohorts pay the static prior.
    """
    if not impl_shortfall_enabled():
        return 0.0
    meas = measured_implementation_shortfall_cents(evidence, asset, side, basis)
    vals = [v for v in (meas, fill_quality_meas) if v is not None]
    if not vals:
        return impl_shortfall_prior_cents()
    return max(0.0, min(impl_shortfall_cap_cents(), max(vals)))


# ---------------------------------------------------------------------------
# Edge-bias correction (2026-10-16): measured claim-vs-realized error
# ---------------------------------------------------------------------------
#
# The evidence artifact's ``edge_bias.by_source`` block carries the decayed,
# per-market-normalized mean of ``expected_net_ev_cents - cf_pnl_cents`` per
# ``ASSET|side|entry_source`` cohort — computed on EVERY settled candidate
# (fills *and* vetoed evals), so it sees the selection bias the gate itself
# induces: cohorts the model over-claims sit on the veto side of the gate
# with negative realized PnL, and cohorts it under-claims sit there with
# positive realized PnL.  A flat reserve cannot represent opposite-signed
# biases; this correction can.
#
# Sign convention: positive correction = the cohort historically over-claims
# (charged as extra reserve, suppressing phantom edge); negative correction
# = measured under-claim (bounded rebate into net edge, admitting the missed
# winners the argmax was ranking below their over-claiming siblings).  The
# rebate direction additionally requires the under-claim to clear a
# one-sided significance bound so a lucky small sample cannot bank itself.

def edge_bias_enabled() -> bool:
    return _env_flag("MERID_EDGE_BIAS_CORRECTION", True)


def edge_bias_min_neff() -> float:
    """Effective market count before a cohort's measured bias is trusted."""
    return _env_float("MERID_EDGE_BIAS_MIN_NEFF", 12.0)


def edge_bias_prior_k() -> float:
    """Empirical-Bayes shrinkage prior toward zero bias."""
    return _env_float("MERID_EDGE_BIAS_PRIOR_K", 8.0)


def edge_bias_cap_cents() -> float:
    """Max extra reserve a measured over-claim can add."""
    return _env_float("MERID_EDGE_BIAS_CAP_CENTS", 8.0)


def edge_bias_rebate_cap_cents() -> float:
    """Max rebate a confidently-measured under-claim can earn — tighter than
    the charge cap because rebates admit flow."""
    return _env_float("MERID_EDGE_BIAS_REBATE_CAP_CENTS", 4.0)


def edge_bias_rebate_z() -> float:
    """One-sided significance the under-claim must clear before any rebate.
    z=1.0 ~ 84% one-sided confidence that the true gap is negative."""
    return _env_float("MERID_EDGE_BIAS_REBATE_Z", 1.0)


def edge_bias_price_bands_enabled() -> bool:
    """When on, the edge-bias lookup prefers held-price-banded cohort keys
    (``ASSET|side|src|price_bucket`` / ``ASSET|side|*|price_bucket``)
    emitted by the evidence refresh, falling back through the pooled keys.
    Off (default) preserves the pooled-only lookup exactly."""
    return _env_flag("MERID_EDGE_BIAS_PRICE_BANDS", False)


def _edge_bias_source(asset: str, side: str, basis: str) -> str:
    """Decision-side entry-source key matching counterfactual_entry_source:
    ask-basis evals price at ``{side}_ask``; bid-basis (post-only maker)
    evals price at the opposite bid's complement."""
    s = str(side).lower()
    if str(basis).lower() == "bid":
        return "no_bid_complement" if s == "yes" else "yes_bid_complement"
    return f"{s}_ask"


def _edge_bias_neff(rec: Dict[str, Any]) -> float:
    """Epoch-aware effective sample count for an edge-bias cohort record."""
    if evidence_epoch_ts() > 0.0:
        return float(rec.get("n_eff_post") or 0.0)
    return float(rec.get("n_eff") or 0.0)


def _edge_bias_lookup(
    evidence: Optional[Dict[str, Any]],
    asset: str,
    side: str,
    basis: str,
    price_cents: Optional[float] = None,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Resolve the edge-bias cohort record and the key that supplied it.

    Legacy path (price bands off): first existing of
    ``ASSET|side|src`` then ``ASSET|side|*``.  Banded path: candidates run
    most-specific to most-pooled — ``src|band``, ``*|band``, ``src``,
    ``*`` — and the first record whose epoch-aware n_eff clears
    ``edge_bias_min_neff`` wins, so a thin band cannot shadow a thicker
    pooled cohort (and vice versa a measured band beats the pooled mix).
    """
    block = (evidence or {}).get("edge_bias")
    recs = (block or {}).get("by_source")
    if not isinstance(recs, dict):
        return None, None
    a = (str(asset).upper()) or "UNKNOWN"
    s = str(side).lower()
    src = _edge_bias_source(a, s, basis)
    if not (edge_bias_price_bands_enabled() and price_cents is not None):
        for key in (f"{a}|{s}|{src}", f"{a}|{s}|*"):
            rec = recs.get(key)
            if isinstance(rec, dict):
                return key, rec
        return None, None
    band = price_bucket(price_cents)
    candidates = (
        f"{a}|{s}|{src}|{band}",
        f"{a}|{s}|*|{band}",
        f"{a}|{s}|{src}",
        f"{a}|{s}|*",
    )
    first: Optional[Tuple[str, Dict[str, Any]]] = None
    for key in candidates:
        rec = recs.get(key)
        if not isinstance(rec, dict):
            continue
        if first is None:
            first = (key, rec)
        if _edge_bias_neff(rec) >= edge_bias_min_neff():
            return key, rec
    return first if first is not None else (None, None)


def _edge_bias_rec(
    evidence: Optional[Dict[str, Any]],
    asset: str,
    side: str,
    basis: str,
    price_cents: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    return _edge_bias_lookup(evidence, asset, side, basis, price_cents)[1]


def edge_bias_provenance(
    evidence: Optional[Dict[str, Any]],
    asset: str,
    side: str,
    basis: str,
    price_cents: Optional[float] = None,
) -> Dict[str, Any]:
    """Resolved cohort identity for the edge-bias correction (metadata only).

    ``{"key", "n_eff", "gap_wsum", "correction_cents"}`` names the exact
    ``by_source`` cohort consumed (or the ``ASSET|side|*`` fallback) along
    with its effective sample count — the audit fields needed to reproduce
    which measured population a charge or rebate came from.
    """
    key, rec = _edge_bias_lookup(evidence, asset, side, basis, price_cents)
    if rec is None:
        return {"key": None, "n_eff": 0.0, "gap_wsum": None, "correction_cents": 0.0}
    if evidence_epoch_ts() > 0.0:
        n_eff = float(rec.get("n_eff_post") or 0.0)
        wsum = float(rec.get("gap_wsum_post") or 0.0)
    else:
        n_eff = float(rec.get("n_eff") or 0.0)
        wsum = float(rec.get("gap_wsum") or 0.0)
    return {
        "key": key,
        "n_eff": n_eff,
        "gap_wsum": wsum,
        "correction_cents": edge_bias_correction_cents(
            evidence, asset, side, basis, price_cents
        ),
    }


def edge_bias_correction_cents(
    evidence: Optional[Dict[str, Any]],
    asset: str,
    side: str,
    basis: str,
    price_cents: Optional[float] = None,
) -> float:
    """Signed claim-vs-realized correction for this cohort (cents).

    Returns a positive value when the cohort's measured ``claimed net -
    realized pnl`` gap is positive (over-claim -> extra reserve) and a
    negative value when the gap is confidently negative (under-claim ->
    bounded rebate).  Standing follows the same epoch rule as the toxic
    cells: when ``MERID_EVIDENCE_EPOCH_TS`` is set only post-epoch mass
    counts; unset, the full window applies (legacy).
    """
    if not edge_bias_enabled():
        return 0.0
    rec = _edge_bias_rec(evidence, asset, side, basis, price_cents)
    if rec is None:
        return 0.0
    if evidence_epoch_ts() > 0.0:
        n_eff = float(rec.get("n_eff_post") or 0.0)
        wsum = float(rec.get("gap_wsum_post") or 0.0)
        sqsum = float(rec.get("gap_sq_wsum_post") or 0.0)
    else:
        n_eff = float(rec.get("n_eff") or 0.0)
        wsum = float(rec.get("gap_wsum") or 0.0)
        sqsum = float(rec.get("gap_sq_wsum") or 0.0)
    if n_eff < edge_bias_min_neff() or n_eff <= 0.0:
        return 0.0
    mean = wsum / n_eff
    var = max(0.0, sqsum / n_eff - mean * mean)
    se = math.sqrt(var / n_eff) if n_eff > 0.0 else 0.0
    shrunk = wsum / (n_eff + edge_bias_prior_k())
    if shrunk > 0.0:
        return min(edge_bias_cap_cents(), shrunk)
    # Rebate only on a confident under-claim: the upper significance bound
    # of the measured gap must still sit below zero.
    if mean + edge_bias_rebate_z() * se < 0.0:
        return -min(edge_bias_rebate_cap_cents(), -shrunk)
    return 0.0


# ---------------------------------------------------------------------------
# Cell dimensions
# ---------------------------------------------------------------------------

def price_bucket(price_cents: Optional[float]) -> str:
    """Canonical held-price bucket label."""
    if price_cents is None:
        return "unknown"
    p = int(round(float(price_cents)))
    if p <= 9:
        return "01-09"
    if p <= 24:
        return "10-24"
    if p <= 49:
        return "25-49"
    if p <= 74:
        return "50-74"
    if p <= 89:
        return "75-89"
    return "90-100"


def tte_bucket(tte_seconds: Optional[float]) -> str:
    """Time-to-expiry bucket for a 15-minute (900s) market."""
    if tte_seconds is None:
        return "unknown"
    t = float(tte_seconds)
    if t > 600.0:
        return "early"
    if t > 300.0:
        return "mid"
    if t > 120.0:
        return "late"
    return "final"


def cell_key(
    asset: str, side: str, price_cents: Optional[float], tte_seconds: Optional[float]
) -> str:
    return (
        f"{str(asset).upper()}|{str(side).lower()}|"
        f"{price_bucket(price_cents)}|{tte_bucket(tte_seconds)}"
    )


# Deterministic fallback chain, most specific -> most pooled.  The dims tuple
# names which cell fields must match at that level.
_HIERARCHY: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("asset_side_price_tte", ("asset", "side", "price_bucket", "tte_bucket")),
    ("asset_side_price", ("asset", "side", "price_bucket")),
    ("asset_side_tte", ("asset", "side", "tte_bucket")),
    ("asset_side", ("asset", "side")),
    ("side_price_tte", ("side", "price_bucket", "tte_bucket")),
    ("side_price", ("side", "price_bucket")),
    ("side", ("side",)),
    ("global", ()),
)

# Levels whose dims are specific enough to support a matched hard block.
_HARD_BLOCK_LEVELS = ("asset_side_price_tte", "asset_side_price")

# Levels that may be *scored* by the LCB net-EV check.  A win-rate posterior
# is only meaningful against a comparable cost basis, so every scored level
# matches the candidate's price bucket; all other chain levels (asset_side,
# side, global) inform the Beta prior but can never veto at a mismatched
# price — the flaw the old asset-side gate had.
_SCORED_LEVELS = (
    "asset_side_price_tte",
    "asset_side_price",
    "side_price_tte",
    "side_price",
)


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

@dataclass
class CellAgg:
    """Decayed, market-normalized aggregate for one evidence level."""

    n_eff: float = 0.0
    n_raw: int = 0
    w: float = 0.0
    l: float = 0.0
    entry_wsum: float = 0.0
    recent_w: float = 0.0
    recent_l: float = 0.0
    recent_n: int = 0
    n_eff_post: float = 0.0
    n_raw_post: int = 0
    w_post: float = 0.0
    l_post: float = 0.0
    entry_wsum_post: float = 0.0

    @property
    def n(self) -> float:
        return self.w + self.l

    @property
    def wr(self) -> float:
        return self.w / self.n if self.n > 0 else 0.0

    @property
    def avg_entry_cents(self) -> float:
        return self.entry_wsum / self.n_eff if self.n_eff > 0 else 0.0

    @property
    def avg_entry_cents_post(self) -> float:
        return (
            self.entry_wsum_post / self.n_eff_post
            if self.n_eff_post > 0
            else self.avg_entry_cents
        )

    @property
    def recent_wr(self) -> Optional[float]:
        rn = self.recent_w + self.recent_l
        return self.recent_w / rn if rn > 0 else None

    def add(self, cell: Dict[str, Any]) -> None:
        self.w += float(cell.get("w") or 0.0)
        self.l += float(cell.get("l") or 0.0)
        self.n_eff += float(cell.get("n_eff") or 0.0)
        self.n_raw += int(cell.get("n_raw") or 0)
        self.entry_wsum += float(cell.get("entry_wsum") or 0.0)
        self.recent_w += float(cell.get("recent_w") or 0.0)
        self.recent_l += float(cell.get("recent_l") or 0.0)
        self.recent_n += int(cell.get("recent_n") or 0)
        self.w_post += float(cell.get("w_post") or 0.0)
        self.l_post += float(cell.get("l_post") or 0.0)
        self.n_eff_post += float(cell.get("n_eff_post") or 0.0)
        self.n_raw_post += int(cell.get("n_raw_post") or 0)
        self.entry_wsum_post += float(cell.get("entry_wsum_post") or 0.0)

    def minus(self, other: "CellAgg") -> "CellAgg":
        """Leave-one-out aggregate: this level excluding ``other``'s cells."""
        return CellAgg(
            w=max(0.0, self.w - other.w),
            l=max(0.0, self.l - other.l),
            n_eff=max(0.0, self.n_eff - other.n_eff),
            n_raw=max(0, self.n_raw - other.n_raw),
            entry_wsum=max(0.0, self.entry_wsum - other.entry_wsum),
            recent_w=max(0.0, self.recent_w - other.recent_w),
            recent_l=max(0.0, self.recent_l - other.recent_l),
            recent_n=max(0, self.recent_n - other.recent_n),
            w_post=max(0.0, self.w_post - other.w_post),
            l_post=max(0.0, self.l_post - other.l_post),
            n_eff_post=max(0.0, self.n_eff_post - other.n_eff_post),
            n_raw_post=max(0, self.n_raw_post - other.n_raw_post),
            entry_wsum_post=max(
                0.0, self.entry_wsum_post - other.entry_wsum_post
            ),
        )


_LEVEL_DIMS = {name: dims for name, dims in _HIERARCHY}


def _find_loo_parent(
    chain: List[Tuple[str, "CellAgg"]],
    used_idx: int,
    used_dims: Tuple[str, ...],
    used_agg: "CellAgg",
) -> Tuple[Optional[str], Optional["CellAgg"]]:
    """Nearest broader level's leave-one-out aggregate for ``used_agg``.

    A level is a valid parent only if its dims are a strict subset of the
    used level's dims (e.g. ``asset_side_price`` is not a parent of
    ``asset_side_tte``).  The used level's own cells are subtracted so the
    prior reflects the sibling cohort, not the cell itself.
    """
    for pname, pagg in chain[used_idx + 1:]:
        if not set(_LEVEL_DIMS[pname]) <= set(used_dims):
            continue
        rem = pagg.minus(used_agg)
        if rem.n_eff >= min_parent_neff():
            return pname, rem
    return None, None


def _cell_dims(key: str) -> Tuple[str, str, str, str]:
    parts = key.split("|")
    if len(parts) != 4:
        return ("", "", "", "")
    return (parts[0], parts[1], parts[2], parts[3])


def aggregate_at_level(
    cells: Dict[str, Dict[str, Any]],
    asset: str,
    side: str,
    price_b: str,
    tte_b: str,
    level_dims: Tuple[str, ...],
) -> CellAgg:
    """Sum every finest-grain cell matching ``level_dims`` for this candidate."""
    target = {
        "asset": str(asset).upper(),
        "side": str(side).lower(),
        "price_bucket": price_b,
        "tte_bucket": tte_b,
    }
    agg = CellAgg()
    for key, cell in cells.items():
        if not isinstance(cell, dict):
            continue
        a, s, pb, tb = _cell_dims(key)
        dims = {"asset": a, "side": s, "price_bucket": pb, "tte_bucket": tb}
        if all(dims[d] == target[d] for d in level_dims):
            agg.add(cell)
    return agg


def _cell_measurements(cell: Dict[str, Any]) -> Tuple[float, ...]:
    """Extract the additive cell fields once per scan instead of once per level."""
    return (
        float(cell.get("w") or 0.0),
        float(cell.get("l") or 0.0),
        float(cell.get("n_eff") or 0.0),
        int(cell.get("n_raw") or 0),
        float(cell.get("entry_wsum") or 0.0),
        float(cell.get("recent_w") or 0.0),
        float(cell.get("recent_l") or 0.0),
        int(cell.get("recent_n") or 0),
        float(cell.get("w_post") or 0.0),
        float(cell.get("l_post") or 0.0),
        float(cell.get("n_eff_post") or 0.0),
        int(cell.get("n_raw_post") or 0),
        float(cell.get("entry_wsum_post") or 0.0),
    )


def _add_measurements(agg: CellAgg, vals: Tuple[float, ...]) -> None:
    """Apply ``_cell_measurements`` output using the same semantics as CellAgg.add."""
    (
        w, l, n_eff, n_raw, entry_wsum,
        recent_w, recent_l, recent_n,
        w_post, l_post, n_eff_post, n_raw_post, entry_wsum_post,
    ) = vals
    agg.w += w
    agg.l += l
    agg.n_eff += n_eff
    agg.n_raw += n_raw
    agg.entry_wsum += entry_wsum
    agg.recent_w += recent_w
    agg.recent_l += recent_l
    agg.recent_n += recent_n
    agg.w_post += w_post
    agg.l_post += l_post
    agg.n_eff_post += n_eff_post
    agg.n_raw_post += n_raw_post
    agg.entry_wsum_post += entry_wsum_post


def _aggregate_hierarchy(
    cells: Dict[str, Dict[str, Any]],
    asset: str,
    side: str,
    price_b: str,
    tte_b: str,
) -> List[Tuple[str, CellAgg]]:
    """Build every policy-level aggregate with one parse/pass over the cells."""
    target = (str(asset).upper(), str(side).lower(), price_b, tte_b)
    positions = {"asset": 0, "side": 1, "price_bucket": 2, "tte_bucket": 3}
    hierarchy = tuple((idx, tuple(positions[dim] for dim in dims)) for idx, (_, dims) in enumerate(_HIERARCHY))
    chain = [(name, CellAgg()) for name, _ in _HIERARCHY]

    for key, cell in cells.items():
        if not isinstance(cell, dict):
            continue
        dims = _cell_dims(key)
        vals = _cell_measurements(cell)
        for idx, dim_positions in hierarchy:
            if all(dims[pos] == target[pos] for pos in dim_positions):
                _add_measurements(chain[idx][1], vals)

    return chain


# ---------------------------------------------------------------------------
# Posterior
# ---------------------------------------------------------------------------

def _beta_lcb(alpha: float, bet: float, q: float) -> float:
    """q-quantile of Beta(alpha, beta); Wilson-style approx if scipy missing."""
    alpha = max(alpha, 1e-9)
    bet = max(bet, 1e-9)
    if _betaincinv is not None:
        try:
            value = float(_betaincinv(alpha, bet, q))
            if math.isfinite(value) and 0.0 <= value <= 1.0:
                return value
        except Exception:
            pass
    if _beta_dist is not None:
        try:
            return float(_beta_dist.ppf(q, alpha, bet))
        except Exception:
            pass
    # Normal approx of a beta posterior lower bound.
    n = alpha + bet
    mean = alpha / n
    var = alpha * bet / (n * n * (n + 1.0))
    z = 1.2816 if q <= 0.10 else 1.6449  # q=0.10 / q=0.05
    return max(0.0, min(1.0, mean - z * math.sqrt(var)))


def _beta_std(alpha: float, bet: float) -> float:
    n = alpha + bet
    if n <= 0:
        return 0.0
    return math.sqrt(alpha * bet / (n * n * (n + 1.0)))


@dataclass
class EvidenceDecision:
    allowed: bool
    code: str
    cell_key: str
    evidence_level_used: str
    parent_level: Optional[str]
    effective_independent_n: float
    cell_n_eff: float
    wins_weighted: float
    losses_weighted: float
    n_raw: int
    posterior_mean: float
    posterior_lcb: float
    posterior_std: float
    lcb_net_ev_cents: Optional[float]
    required_margin_cents: float
    sparse_uplift_cents: float
    matching_hard_block: bool
    escape_required: bool
    evidence_stale: bool
    evidence_age_s: Optional[float]
    fallback_reason: Optional[str]
    hard_block_level: Optional[str] = None
    hard_block_ev_cents: Optional[float] = None

    @property
    def admission_state(self) -> str:
        """Spec vocabulary: HARD_BLOCK / SOFT_PENALTY / CHALLENGE_ELIGIBLE /
        NORMAL_ADMISSIBLE / REJECTED — the coarse lane this decision landed in."""
        c = self.code
        if c == "MATCHING_TOXIC_CELL":
            return "HARD_BLOCK"
        if c.startswith("SOFT_PENALTY"):
            return "SOFT_PENALTY"
        if c.startswith("CHALLENGE"):
            return "CHALLENGE_ELIGIBLE"
        if self.allowed and self.escape_required:
            # Bounded post-only trial (sparse/empty evidence or challenge).
            return "CHALLENGE_ELIGIBLE"
        if self.allowed:
            return "NORMAL_ADMISSIBLE"
        return "REJECTED"

    def detail(self) -> Dict[str, Any]:
        return {
            "evidence_policy_version": EVIDENCE_POLICY_VERSION,
            "code": self.code,
            "admission_state": self.admission_state,
            "allowed": self.allowed,
            "cell_key": self.cell_key,
            "evidence_level_used": self.evidence_level_used,
            "parent_level": self.parent_level,
            "effective_independent_n": round(self.effective_independent_n, 2),
            "cell_n_eff": round(self.cell_n_eff, 2),
            "wins_weighted": round(self.wins_weighted, 2),
            "losses_weighted": round(self.losses_weighted, 2),
            "n_raw": self.n_raw,
            "posterior_mean": round(self.posterior_mean, 4),
            "posterior_lcb": round(self.posterior_lcb, 4),
            "posterior_std": round(self.posterior_std, 4),
            "lcb_net_ev_cents": (
                round(self.lcb_net_ev_cents, 2)
                if self.lcb_net_ev_cents is not None
                else None
            ),
            "required_margin_cents": round(self.required_margin_cents, 2),
            "sparse_uplift_cents": round(self.sparse_uplift_cents, 2),
            "matching_hard_block": self.matching_hard_block,
            "escape_required": self.escape_required,
            "evidence_stale": self.evidence_stale,
            "evidence_age_s": (
                round(self.evidence_age_s, 1) if self.evidence_age_s is not None else None
            ),
            "fallback_reason": self.fallback_reason,
            "hard_block_level": self.hard_block_level,
            "hard_block_ev_cents": (
                round(self.hard_block_ev_cents, 2)
                if self.hard_block_ev_cents is not None
                else None
            ),
        }


def _posterior(
    agg: CellAgg,
    parent: Optional[CellAgg],
    ref_cost_frac: Optional[float] = None,
) -> Tuple[float, float, float, float]:
    """Beta(alpha, beta) posterior for a level, given its parent's prior.

    Prior = parent posterior mean held with strength min(parent_n_eff, KAPPA),
    i.e. partial pooling: a dense parent pins a sparse cell to the cohort,
    a dense cell can still pull away from a small parent.

    Cost-basis correction (2026-12-05): the parent's raw pooled win rate is
    *not* transferable across price buckets — a 30c contract wins ~30% of the
    time and an 85c contract ~85% in a calibrated market, so pooling raw win
    rates mixes cost bases the scored-level matching explicitly forbids.
    The transferable information is the cohort's *excess* win rate over its
    own cost basis (calibration edge); the prior mean handed to a cell at a
    different cost basis is therefore::

        m = clamp(ref_cost + (parent_wr - parent_cost), eps, 1 - eps)

    where ``ref_cost_frac`` is the cost basis (fractional price) the posterior
    will be evaluated against — the candidate entry price for the scored
    level, or the cohort's own average entry for hard-block evaluation.
    Without a valid reference or parent cost basis the legacy raw-pool mean
    is retained.
    """
    if parent is not None and parent.n > 0:
        m_raw = parent.w / parent.n if parent.n > 0 else 0.5
        parent_cost = (
            parent.avg_entry_cents / 100.0 if parent.entry_wsum > 0 else 0.0
        )
        if (
            ref_cost_frac is not None
            and 0.0 < parent_cost < 1.0
            and parent.n_eff > 0
        ):
            excess = m_raw - parent_cost
            m = min(max(float(ref_cost_frac) + excess, 0.02), 0.98)
        else:
            m = m_raw
        kappa = min(parent.n_eff, kappa_cap())
        a0 = max(m * kappa, 0.0)
        b0 = max((1.0 - m) * kappa, 0.0)
    else:
        a0 = b0 = 1.0  # uniform
    alpha = a0 + agg.w
    bet = b0 + agg.l
    mean = alpha / (alpha + bet)
    lcb = _beta_lcb(alpha, bet, lcb_quantile())
    return alpha, bet, mean, lcb


def evaluate_missing_artifact(
    asset: str,
    side: str,
    entry_price_cents: Optional[float],
    tte_seconds: Optional[float],
    fee_frac: float,
    margin_frac: float,
    net_edge_cents: Optional[float],
    *,
    artifact_state: str = "missing",
    now: Optional[float] = None,
) -> EvidenceDecision:
    """Fail-closed verdict when the artifact file is absent/unreadable or
    carries no cell data.

    Runs the same empty-evidence economics test (model net edge must clear
    the max sparse-uncertainty uplift, escape-lane only) but re-codes the
    outcome so telemetry proves provenance: a missing artifact can admit a
    *bounded* trial, never an evidence-backed production entry.
    ``artifact_state``: ``missing`` (no readable file), ``empty`` (file
    present, no usable cells) or ``stale`` (evidence_health STALE: cells
    exist but are too old to score as veto or support).
    """
    d = evaluate(
        {}, asset, side, entry_price_cents, tte_seconds,
        fee_frac, margin_frac, net_edge_cents, now=now,
    )
    tag = {
        "missing": "EVIDENCE_ARTIFACT_MISSING",
        "stale": "EVIDENCE_ARTIFACT_STALE",
    }.get(artifact_state, "EVIDENCE_ARTIFACT_EMPTY")
    d.code = f"{tag}_PASS" if d.allowed else tag
    d.fallback_reason = (
        f"artifact {artifact_state}; treated as empty evidence — "
        "bounded-lane admission only, never production"
    )
    return d


def evaluate_unusable(
    asset: str,
    side: str,
    entry_price_cents: Optional[float],
    tte_seconds: Optional[float],
    *,
    age_s: Optional[float],
    reason: str,
) -> EvidenceDecision:
    """Fail-closed verdict for evidence_health UNUSABLE.

    No escape lane, not a soft code: no evidence-dependent admission path
    (formula, escape, challenge, threshold-cell soft override, marginal
    relief) may admit on it.  Lanes that never depended on the artifact keep
    their own gates upstream of this verdict.
    """
    return EvidenceDecision(
        allowed=False,
        code="EVIDENCE_UNUSABLE",
        cell_key=cell_key(asset, str(side).lower(), entry_price_cents, tte_seconds),
        evidence_level_used="none",
        parent_level=None,
        effective_independent_n=0.0,
        cell_n_eff=0.0,
        wins_weighted=0.0,
        losses_weighted=0.0,
        n_raw=0,
        posterior_mean=0.5,
        posterior_lcb=0.5,
        posterior_std=0.5,
        lcb_net_ev_cents=None,
        required_margin_cents=0.0,
        sparse_uplift_cents=0.0,
        matching_hard_block=False,
        escape_required=False,
        evidence_stale=True,
        evidence_age_s=age_s,
        fallback_reason=reason,
    )


def _pick_cells(evidence: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Select the cell aggregate sub-dict for the configured half-life."""
    cells = evidence.get("cells")
    if not isinstance(cells, dict) or not cells:
        return {}
    h = halflife_days()
    for key in (str(int(h)), str(h), f"{h:g}"):
        sub = cells.get(key)
        if isinstance(sub, dict):
            return sub
    # Configured half-life absent: use the artifact's primary variant.
    primary = evidence.get("halflife_days_primary")
    if primary is not None:
        for key in (str(int(primary)), str(primary), f"{float(primary):g}"):
            sub = cells.get(key)
            if isinstance(sub, dict):
                return sub
    # Last resort: first dict-valued entry.
    for sub in cells.values():
        if isinstance(sub, dict):
            return sub
    return {}


def evaluate(
    evidence: Dict[str, Any],
    asset: str,
    side: str,
    entry_price_cents: Optional[float],
    tte_seconds: Optional[float],
    fee_frac: float,
    margin_frac: float,
    net_edge_cents: Optional[float],
    now: Optional[float] = None,
) -> EvidenceDecision:
    """Cell-aware evidence decision for one (asset, side) candidate.

    ``allowed=False`` only on a matched, dense, non-contradicted toxic cell
    (MATCHING_TOXIC_CELL) or when the conservative lower-bound net EV at the
    *current* executable price fails the required margin
    (CELL_EVIDENCE_INSUFFICIENT / ESCAPE_* codes).
    """
    now = time.time() if now is None else float(now)
    side_l = str(side).lower()
    pb = price_bucket(entry_price_cents)
    tb = tte_bucket(tte_seconds)
    ck = cell_key(asset, side_l, entry_price_cents, tte_seconds)

    gen_at = float(evidence.get("generated_at") or 0.0)
    age_s = (now - gen_at) if gen_at > 0 else None
    stale = age_s is not None and age_s > evidence_stale_s()

    cells = _pick_cells(evidence)

    # Parse and scan the evidence map once rather than once per hierarchy tier.
    chain = _aggregate_hierarchy(cells, asset, side_l, pb, tb)
    chain_by_name = {name: agg for name, agg in chain}
    chain_index = {name: idx for idx, (name, _) in enumerate(chain)}
    exact_cell = chain[0][1]  # L0 n_eff drives sparsity/escape flagging

    global_agg = chain[-1][1]

    def _base(**kw) -> EvidenceDecision:
        return EvidenceDecision(
            allowed=kw.pop("allowed"),
            code=kw.pop("code"),
            cell_key=ck,
            evidence_level_used=kw.pop("level", "none"),
            parent_level=kw.pop("parent_level", None),
            effective_independent_n=kw.pop("n_eff", 0.0),
            cell_n_eff=exact_cell.n_eff,
            wins_weighted=kw.pop("w", 0.0),
            losses_weighted=kw.pop("l", 0.0),
            n_raw=kw.pop("n_raw", 0),
            posterior_mean=kw.pop("p_mean", 0.5),
            posterior_lcb=kw.pop("p_lcb", 0.5),
            posterior_std=kw.pop("p_std", 0.5),
            lcb_net_ev_cents=kw.pop("lcb_ev", None),
            required_margin_cents=kw.pop("req_margin", 0.0),
            sparse_uplift_cents=kw.pop("uplift", 0.0),
            matching_hard_block=kw.pop("hard", False),
            escape_required=kw.pop("escape", False),
            evidence_stale=stale,
            evidence_age_s=age_s,
            fallback_reason=kw.pop("fallback", None),
            hard_block_level=kw.pop("hb_level", None),
            hard_block_ev_cents=kw.pop("hb_ev", None),
        )

    if entry_price_cents is None:
        return _base(
            allowed=True, code="NO_EXECUTABLE_PRICE",
            fallback="no executable price; evidence gate skipped",
        )

    # 2026-10-17: pinned-favorite bounded-probe domain.  The 92-98c own-side
    # cohort was classifier-vetoed for the entire evidence history, so the
    # positive-uplift bound below can never admit it — a never-seen bucket
    # always reads *_INSUFFICIENT.  Inside the armed lane window the
    # admission bound becomes the lane's own floor (bounded negative probe,
    # 1-contract bounded size, own durable daily cap) instead of the sparse
    # uplift; a measured-adverse posterior (lcb_ev < 0) still blocks, and
    # toxic/hard blocks above are untouched.  The lane's own durable daily
    # cap substitutes for the shared escape budget — both are read-side
    # checks; the lane counter is consumed at order emission.
    try:
        from merid.prediction import directional_regime as _pf_dr
        _pf = bool(
            _pf_dr.pinned_fav_enabled()
            and _pf_dr.pinned_fav_band_match(entry_price_cents)
        )
    except Exception:
        _pf_dr = None  # type: ignore[assignment]
        _pf = False

    # 2026-10-22: drift/cheap lane reach — same floor-substitution semantics
    # as pf.  Each bounded lane carries a negative net-EV floor by design
    # (drift ~-6c, cheap_no -6c); requiring the generic positive uplift for
    # their bands makes the challenge tier structurally incapable of
    # admitting the exact candidates the lanes exist to rescue.  Band-match
    # only (evaluate() has no basis arg); the lane's own gates (basis, asset,
    # TTE, EV floor, p-floor) still apply downstream in trade_decision.
    _drift = False
    _cheap = False
    try:
        from merid.prediction import drift_lane as _dl
        _drift = bool(
            _dl.drift_enabled() and _dl.drift_band_match(entry_price_cents)
        )
        _cheap = bool(
            side_l == "no"
            and _dl.cheap_no_enabled()
            and _dl.cheap_no_band_match(entry_price_cents)
        )
    except Exception:
        _dl = None  # type: ignore[assignment]
        _drift = False
        _cheap = False

    # Lane-floor substitution for the sparse/empty/challenge bounds below.
    # The lane's own negative floor replaces the generic positive uplift when
    # the candidate sits inside an armed bounded lane — otherwise the
    # positive-uplift bound can never admit the exact candidates the lanes
    # exist to rescue.  Lane caps are enforced at emission (evaluate() has no
    # ticker for the per-ticker bound); pf keeps its own read-side cap check.
    if _pf and _pf_dr is not None:
        _lane_req_edge: Optional[float] = float(
            _pf_dr._pinned_fav_min_ev_cents_at_tte(tte_seconds)
        )
    elif _drift and _dl is not None:
        _lane_req_edge = float(_dl.drift_min_ev_cents())
    elif _cheap and _dl is not None:
        _lane_req_edge = float(_dl.cheap_no_min_ev_cents())
    else:
        _lane_req_edge = None
    _lane_reach = _lane_req_edge is not None

    # -- Hard block: matched cell, toxic, uncontradicted.  Two tiers -------
    # (2026-10-09): dense tier n_eff>=50 needs only the -5c demonstrated-loss
    # floor; a sparse matched cell (n_eff>=8) can still hard-block, but only
    # when toxicity is severe (LCB net EV < -10c at its own cost basis).
    if not stale:
        _epoch = evidence_epoch_ts()
        for hb_name in _HARD_BLOCK_LEVELS:
            hb_dims = dict(_HIERARCHY)[hb_name]
            hb_agg = chain_by_name[hb_name]
            # Standing to hard-block requires current-epoch evidence:
            # outcomes settled before MERID_EVIDENCE_EPOCH_TS remain in the
            # artifact — they feed priors and soft margins — but cannot
            # sustain a veto on their own.  With the epoch unset the
            # observation is the full aggregate (legacy behavior).
            if _epoch > 0.0:
                hb_obs = CellAgg(
                    w=hb_agg.w_post, l=hb_agg.l_post,
                    n_eff=hb_agg.n_eff_post, n_raw=hb_agg.n_raw_post,
                )
            else:
                hb_obs = hb_agg
            if hb_obs.n_eff < hard_sparse_min_neff():
                continue
            # Parent prior = nearest broader level, leave-one-out.  The
            # prior legitimately carries pre-epoch context; the likelihood
            # is current-epoch only.
            idx = chain_index[hb_name]
            _hb_pname, hb_parent = _find_loo_parent(
                chain, idx, hb_dims, hb_agg
            )
            if hb_parent is None and global_agg.n > 0:
                hb_parent = global_agg.minus(hb_agg)
            _hb_cost_basis = (
                hb_agg.avg_entry_cents_post
                if _epoch > 0.0
                else hb_agg.avg_entry_cents
            )
            ha, hb_, hm, hlcb = _posterior(
                hb_obs, hb_parent,
                ref_cost_frac=(
                    _hb_cost_basis / 100.0 if _hb_cost_basis > 0 else None
                ),
            )
            # Toxicity measured at the prices the cohort actually traded:
            # LCB win prob must stay meaningfully below its own cost basis.
            hb_cost = (
                hb_agg.avg_entry_cents_post
                if _epoch > 0.0
                else hb_agg.avg_entry_cents
            )
            hb_ev = (
                (hlcb - hb_cost / 100.0 - float(fee_frac)) * 100.0
            )
            recent_wr = hb_agg.recent_wr
            recent_agrees = (
                recent_wr is None
                or recent_wr < hb_cost / 100.0 + float(fee_frac)
            )
            dense_toxic = (
                hb_obs.n_eff >= hard_min_neff()
                and hb_ev < -abs(hard_ev_floor_c())
            )
            sparse_severe = (
                hard_sparse_tier_enabled()
                and hb_obs.n_eff < hard_min_neff()
                and hb_ev < -abs(hard_sparse_ev_floor_c())
            )
            if (dense_toxic or sparse_severe) and recent_agrees:
                tier = "dense" if dense_toxic else "sparse_severe"
                if hard_block_mode() == "challenge":
                    # Toxic verdict -> bounded challenge, not a veto: the
                    # model's own net edge must clear an elevated reserve,
                    # and the pass rides the shared escape lane.
                    req = (
                        margin_frac * 100.0
                        + sparse_uplift_max_c()
                        + hard_challenge_extra_c()
                    )
                    ok = (
                        net_edge_cents is not None
                        and float(net_edge_cents) >= req
                    )
                    if not ok and rehab_probe_enabled():
                        # Half-open recovery: a blocked cell gets ONE bounded
                        # escape-lane probe per interval when the model's net
                        # edge merely clears the normal margin.  Guaranteed
                        # exploration is the only channel that produces
                        # current-code *fill* evidence; veto counterfactuals
                        # alone can never measure fill quality and can leave
                        # a cell permanently blocked on stale-regime data.
                        if (
                            net_edge_cents is not None
                            and float(net_edge_cents) >= margin_frac * 100.0
                            and escape_lane_enabled()
                            and escape_cap_remaining() > 0
                            and _rehab_probe_due(ck, hb_name, now)
                        ):
                            _record_rehab_probe(ck, hb_name, now)
                            return _base(
                                allowed=True,
                                code="TOXIC_REHAB_PROBE",
                                level=hb_name, n_eff=hb_obs.n_eff,
                                w=hb_obs.w, l=hb_obs.l,
                                n_raw=hb_obs.n_raw,
                                p_mean=hm, p_lcb=hlcb,
                                p_std=_beta_std(ha, hb_),
                                lcb_ev=hb_ev, hard=True, escape=True,
                                hb_level=hb_name, hb_ev=hb_ev,
                                req_margin=margin_frac * 100.0,
                                uplift=0.0,
                                fallback=(
                                    "toxic-cell rehabilitation probe; "
                                    "bounded escape-lane exploration"
                                ),
                            )
                    if ok and not escape_lane_enabled():
                        return _base(
                            allowed=False,
                            code="TOXIC_CHALLENGE_LANE_DISABLED",
                            level=hb_name, n_eff=hb_obs.n_eff,
                            w=hb_obs.w, l=hb_obs.l, n_raw=hb_obs.n_raw,
                            p_mean=hm, p_lcb=hlcb, p_std=_beta_std(ha, hb_),
                            lcb_ev=hb_ev, hard=True, escape=True,
                            hb_level=hb_name, hb_ev=hb_ev, req_margin=req,
                            uplift=sparse_uplift_max_c(),
                            fallback="toxic-cell challenge requires escape "
                                     "lane; lane disabled",
                        )
                    if ok and escape_cap_remaining() <= 0:
                        return _base(
                            allowed=False,
                            code="TOXIC_CHALLENGE_CAP_EXHAUSTED",
                            level=hb_name, n_eff=hb_obs.n_eff,
                            w=hb_obs.w, l=hb_obs.l, n_raw=hb_obs.n_raw,
                            p_mean=hm, p_lcb=hlcb, p_std=_beta_std(ha, hb_),
                            lcb_ev=hb_ev, hard=True, escape=True,
                            hb_level=hb_name, hb_ev=hb_ev, req_margin=req,
                            uplift=sparse_uplift_max_c(),
                            fallback="daily escape-lane submission cap reached",
                        )
                    if ok:
                        return _base(
                            allowed=True, code="TOXIC_CHALLENGE_PASS",
                            level=hb_name, n_eff=hb_obs.n_eff,
                            w=hb_obs.w, l=hb_obs.l, n_raw=hb_obs.n_raw,
                            p_mean=hm, p_lcb=hlcb, p_std=_beta_std(ha, hb_),
                            lcb_ev=hb_ev, hard=True, escape=True,
                            hb_level=hb_name, hb_ev=hb_ev, req_margin=req,
                            uplift=sparse_uplift_max_c(),
                            fallback=(
                                f"toxic-cell challenge: model edge "
                                f"{float(net_edge_cents):+.1f}c cleared "
                                f"{req:.1f}c reserve vs {tier} toxic cell "
                                f"(n_eff={hb_obs.n_eff:.1f}, "
                                f"lcb_ev={hb_ev:+.1f}c)"
                            ),
                        )
                return _base(
                    allowed=False, code="MATCHING_TOXIC_CELL",
                    level=hb_name, n_eff=hb_obs.n_eff, w=hb_obs.w, l=hb_obs.l,
                    n_raw=hb_obs.n_raw, p_mean=hm, p_lcb=hlcb,
                    p_std=_beta_std(ha, hb_), lcb_ev=hb_ev, hard=True,
                    hb_level=hb_name, hb_ev=hb_ev,
                    fallback=(
                        f"matched {tier} toxic cell "
                        f"(n_eff={hb_obs.n_eff:.1f}, lcb_ev={hb_ev:+.1f}c) "
                        "with no contrary recent evidence"
                    ),
                )

    if not cells:
        # No cell data at all: no probability evidence to gate on.  The
        # uncertainty reserve is economic: the side's own net edge must clear
        # the max sparse uplift rather than a posterior bound.
        uplift = sparse_uplift_max_c()
        req_edge = _lane_req_edge if _lane_req_edge is not None else uplift
        ok = (
            net_edge_cents is not None
            and float(net_edge_cents) >= req_edge
        )
        if ok and not _pf and not escape_lane_enabled():
            return _base(
                allowed=False, code="ESCAPE_LANE_DISABLED", level="none",
                uplift=uplift, req_margin=req_edge, escape=True,
                fallback="no cell evidence; escape lane disabled",
            )
        if ok and _pf and _pf_dr.pinned_fav_cap_remaining() <= 0:
            return _base(
                allowed=False, code="PINNED_FAV_CAP_EXHAUSTED", level="none",
                uplift=uplift, req_margin=req_edge, escape=True,
                fallback="daily pinned-fav lane submission cap reached",
            )
        if ok and not _pf and escape_cap_remaining() <= 0:
            return _base(
                allowed=False, code="ESCAPE_CAP_EXHAUSTED", level="none",
                uplift=uplift, req_margin=req_edge, escape=True,
                fallback="daily escape-lane submission cap reached",
            )
        return _base(
            allowed=bool(ok),
            code="EVIDENCE_EMPTY_PASS" if ok else "EVIDENCE_EMPTY_INSUFFICIENT",
            level="none", uplift=uplift, req_margin=req_edge,
            escape=True,
            fallback="no cell evidence; required max uncertainty uplift on model edge",
        )

    # -- Scored level: first *price-matched* level with adequate sample -------
    # Cross-price pooling mixes different cost bases (the 61c cohort's win
    # rate does not bound a 24c entry's EV), so only levels matching the
    # candidate's price bucket produce a posterior bound.  All other chain
    # levels inform that posterior through the leave-one-out parent prior.
    used_idx: Optional[int] = None
    for i, (_name, _agg) in enumerate(chain):
        if _name in _SCORED_LEVELS and _agg.n_eff >= min_cell_neff():
            used_idx = i
            break

    if used_idx is None:
        # No adequately-sampled price-matched evidence at any level.  The
        # uncertainty reserve is economic: the model's own net edge must
        # clear the max sparse uplift, and the pass is escape-lane only.
        uplift = sparse_uplift_max_c()
        req_edge = _lane_req_edge if _lane_req_edge is not None else uplift
        ok = (
            net_edge_cents is not None
            and float(net_edge_cents) >= req_edge
        )
        if ok and not _pf and not escape_lane_enabled():
            return _base(
                allowed=False, code="ESCAPE_LANE_DISABLED", level="none",
                uplift=uplift, req_margin=req_edge, escape=True,
                fallback="no adequately-sampled price-matched cell; escape lane disabled",
            )
        if ok and _pf and _pf_dr.pinned_fav_cap_remaining() <= 0:
            return _base(
                allowed=False, code="PINNED_FAV_CAP_EXHAUSTED", level="none",
                uplift=uplift, req_margin=req_edge, escape=True,
                fallback="daily pinned-fav lane submission cap reached",
            )
        if ok and not _pf and escape_cap_remaining() <= 0:
            return _base(
                allowed=False, code="ESCAPE_CAP_EXHAUSTED", level="none",
                uplift=uplift, req_margin=req_edge, escape=True,
                fallback="daily escape-lane submission cap reached",
            )
        return _base(
            allowed=bool(ok),
            code="SPARSE_MATCHED_PASS" if ok else "SPARSE_MATCHED_INSUFFICIENT",
            level="none", uplift=uplift, req_margin=req_edge, escape=True,
            fallback="no adequately-sampled price-matched cell; "
                     "required max uncertainty uplift on model edge",
        )

    used_name, used_agg = chain[used_idx]

    # Parent = nearest broader level, leave-one-out on the used level's cells.
    used_dims = _LEVEL_DIMS[used_name]
    parent_name, parent_agg = _find_loo_parent(
        chain, used_idx, used_dims, used_agg
    )

    alpha, bet, mean, lcb = _posterior(
        used_agg, parent_agg,
        ref_cost_frac=(
            float(entry_price_cents) / 100.0
            if entry_price_cents is not None
            else None
        ),
    )
    std = _beta_std(alpha, bet)

    # Sparse-uncertainty uplift: keyed off the *exact* cell's effective n —
    # a dense pooled parent cannot clear the uncertainty reserve for a cell
    # that has never traded on its own.  Saturates below the "full" band.
    sparsity = max(0.0, 1.0 - exact_cell.n_eff / max(sparse_full_neff(), 1.0))
    uplift = sparse_uplift_max_c() * sparsity
    if stale:
        uplift = sparse_uplift_max_c()

    req_margin = margin_frac * 100.0 + uplift
    lcb_ev = (lcb - float(entry_price_cents) / 100.0 - float(fee_frac)) * 100.0

    # 2026-10-09: a stale artifact can never authorize production.  Any pass
    # on stale evidence is escape-lane only (bounded, separately capped).
    escape = exact_cell.n_eff < sparse_full_neff() or stale
    if _pf:
        # Pinned-fav probe bound on a scored level: the measured posterior
        # LCB itself is the evidence — the lane asks only that the cohort
        # is not a *measured loser* (lcb_ev >= 0), not that it clear the
        # margin+uplift hurdle built for unproven model claims.  Adverse
        # measured evidence still routes to the adaptive/block paths below.
        ok = lcb_ev >= 0.0
    else:
        ok = lcb_ev >= req_margin

    def _escape_gate(ok_pass: bool, code_off: str, code_cap: str,
                     fb_off: str, fb_cap: str) -> Optional[EvidenceDecision]:
        """Shared bounded-lane gate for sparse/challenge/soft-penalty passes."""
        if not ok_pass:
            return None
        if _pf:
            # The pinned lane is its own bounded route — the shared escape
            # lane's enable flag and daily budget do not apply; the lane's
            # durable counter does.
            if _pf_dr.pinned_fav_cap_remaining() <= 0:
                return _base(
                    allowed=False, code="PINNED_FAV_CAP_EXHAUSTED",
                    level=used_name, parent_level=parent_name,
                    n_eff=used_agg.n_eff, w=used_agg.w, l=used_agg.l,
                    n_raw=used_agg.n_raw, p_mean=mean, p_lcb=lcb, p_std=std,
                    lcb_ev=lcb_ev, req_margin=req_margin, uplift=uplift,
                    escape=True,
                    fallback="daily pinned-fav lane submission cap reached",
                )
            return None
        if not escape_lane_enabled():
            return _base(
                allowed=False, code=code_off,
                level=used_name, parent_level=parent_name,
                n_eff=used_agg.n_eff, w=used_agg.w, l=used_agg.l,
                n_raw=used_agg.n_raw, p_mean=mean, p_lcb=lcb, p_std=std,
                lcb_ev=lcb_ev, req_margin=req_margin, uplift=uplift,
                escape=True, fallback=fb_off,
            )
        if escape_cap_remaining() <= 0:
            return _base(
                allowed=False, code=code_cap,
                level=used_name, parent_level=parent_name,
                n_eff=used_agg.n_eff, w=used_agg.w, l=used_agg.l,
                n_raw=used_agg.n_raw, p_mean=mean, p_lcb=lcb, p_std=std,
                lcb_ev=lcb_ev, req_margin=req_margin, uplift=uplift,
                escape=True, fallback=fb_cap,
            )
        return None

    if ok:
        if escape:
            gated = _escape_gate(
                True, "ESCAPE_LANE_DISABLED", "ESCAPE_CAP_EXHAUSTED",
                "sparse cell requires escape lane; lane disabled",
                "daily escape-lane submission cap reached",
            )
            if gated is not None:
                return gated
        return _base(
            allowed=True, code="CELL_EVIDENCE_PASS",
            level=used_name, parent_level=parent_name,
            n_eff=used_agg.n_eff, w=used_agg.w, l=used_agg.l,
            n_raw=used_agg.n_raw, p_mean=mean, p_lcb=lcb, p_std=std,
            lcb_ev=lcb_ev, req_margin=req_margin, uplift=uplift,
            escape=escape,
            fallback=(
                None if used_idx == 0
                else f"exact cell sparse (n_eff={exact_cell.n_eff:.1f}); "
                     f"fell back to {used_name}"
            ),
        )

    # -- Adaptive states ----------------------------------------------------
    # The matched-cell posterior LCB cannot clear the required margin at the
    # current price.  Instead of an unconditional permanent block:
    #   CHALLENGE_ELIGIBLE - recent *matched* outcomes already contradict the
    #       stale-looking prior (recent win rate >= this entry's break-even).
    #       Admits a bounded trial: model net edge must clear the sparse
    #       uncertainty uplift; execution is escape-lane (post-only, 1
    #       contract, shared daily cap).
    #   SOFT_PENALTY - no contradiction, evidence merely insufficient.  Admits
    #       only when the model's own net edge clears an elevated reserve
    #       (margin + uplift + soft_penalty_extra), again through the lane.
    #   otherwise CELL_EVIDENCE_INSUFFICIENT - reject as before.
    if adaptive_states_enabled() and not stale:
        breakeven_wr = float(entry_price_cents) / 100.0 + float(fee_frac)
        rec_n, rec_wr = used_agg.recent_n, used_agg.recent_wr
        if (
            (rec_wr is None or rec_n < challenge_min_recent_n())
            and exact_cell.recent_n >= challenge_min_recent_n()
        ):
            rec_n, rec_wr = exact_cell.recent_n, exact_cell.recent_wr
        contradicts = (
            rec_wr is not None
            and rec_n >= challenge_min_recent_n()
            and rec_wr >= breakeven_wr
        )
        if contradicts:
            # The stale posterior disagrees, so the model must still clear the
            # ordinary all-in margin (base margin + uncertainty uplift) on its
            # own edge — the challenge is bounded, not free.  Candidates
            # inside an armed bounded lane (pf/drift/cheap) test against the
            # lane's own floor instead — the lane floor IS the risk bound.
            ch_ok = (
                net_edge_cents is not None
                and float(net_edge_cents) >= (
                    _lane_req_edge
                    if _lane_req_edge is not None
                    else req_margin
                )
            )
            gated = _escape_gate(
                ch_ok, "CHALLENGE_LANE_DISABLED", "CHALLENGE_CAP_EXHAUSTED",
                "challenge lane requires escape lane; lane disabled",
                "daily escape-lane submission cap reached (challenge)",
            )
            if gated is not None:
                return gated
            return _base(
                allowed=bool(ch_ok),
                code="CHALLENGE_ELIGIBLE" if ch_ok else "CHALLENGE_INSUFFICIENT",
                level=used_name, parent_level=parent_name,
                n_eff=used_agg.n_eff, w=used_agg.w, l=used_agg.l,
                n_raw=used_agg.n_raw, p_mean=mean, p_lcb=lcb, p_std=std,
                lcb_ev=lcb_ev, req_margin=req_margin, uplift=uplift,
                escape=True,
                fallback=(
                    f"recent matched outcomes contradict prior "
                    f"(recent_wr={rec_wr:.2f} on n={rec_n} >= "
                    f"breakeven={breakeven_wr:.2f}); bounded challenge"
                ),
            )
        if not _pf:
            soft_req = (
                margin_frac * 100.0 + uplift + soft_penalty_extra_c(side_l)
            )
            soft_ok = (
                net_edge_cents is not None
                and float(net_edge_cents) >= soft_req
            )
            gated = _escape_gate(
                soft_ok, "SOFT_PENALTY_LANE_DISABLED", "ESCAPE_CAP_EXHAUSTED",
                "soft-penalty pass requires escape lane; lane disabled",
                "daily escape-lane submission cap reached",
            )
            if gated is not None:
                return gated
            return _base(
                allowed=bool(soft_ok),
                code=(
                    "SOFT_PENALTY_PASS" if soft_ok
                    else "SOFT_PENALTY_INSUFFICIENT"
                ),
                level=used_name, parent_level=parent_name,
                n_eff=used_agg.n_eff, w=used_agg.w, l=used_agg.l,
                n_raw=used_agg.n_raw, p_mean=mean, p_lcb=lcb, p_std=std,
                lcb_ev=lcb_ev, req_margin=soft_req, uplift=uplift,
                escape=True,
                fallback=(
                    "matched cell LCB insufficient; model edge tested against "
                    "elevated soft-penalty reserve"
                ),
            )
        # Pinned-fav: lcb_ev < 0 with no recent contradiction is a measured
        # adverse posterior, not "insufficient evidence" — the lane probes
        # an unproven cohort, never a measured loser (that is survivorship
        # bias).  Falls through to CELL_EVIDENCE_INSUFFICIENT.

    return _base(
        allowed=False, code="CELL_EVIDENCE_INSUFFICIENT",
        level=used_name, parent_level=parent_name,
        n_eff=used_agg.n_eff, w=used_agg.w, l=used_agg.l,
        n_raw=used_agg.n_raw, p_mean=mean, p_lcb=lcb, p_std=std,
        lcb_ev=lcb_ev, req_margin=req_margin, uplift=uplift,
        escape=escape,
        fallback=(
            None if used_idx == 0
            else f"exact cell sparse (n_eff={exact_cell.n_eff:.1f}); "
                 f"fell back to {used_name}"
        ),
    )


# ---------------------------------------------------------------------------
# Artifact builder (shared by the audit-ledger refresh and offline replays)
# ---------------------------------------------------------------------------

def build_cells_multi(
    rows: List[Dict[str, Any]],
    half_life_days_values,
    now: Optional[float] = None,
    recent_days: float = 14.0,
    epoch_ts: float = 0.0,
) -> Dict[float, Dict[str, Dict[str, Any]]]:
    """Build evidence cells for multiple half-lives in one pass.

    This is the exact multi-output equivalent of calling :func:`build_cells`
    once per half-life.  The production artifact always needs the responsive
    and stable variants; grouping rows, deriving row/cell identity, and
    walking every market twice cost several seconds of GIL time on the live
    15m host.  Keeping the row iteration shared removes that duplicate work
    without changing accumulation order within any one half-life.

    Half-life values are returned under their float key.  Duplicate inputs
    are computed once.
    """
    now = time.time() if now is None else float(now)
    half_specs = []
    seen_halves = set()
    for h in half_life_days_values:
        hv = float(h)
        if hv in seen_halves:
            continue
        seen_halves.add(hv)
        half_specs.append((hv, math.log(2.0) / max(hv, 0.25)))

    rows_by_market: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        entry_cents = row.get("entry_cents")
        if entry_cents is None or not (0 < int(entry_cents) <= 100):
            continue
        mkey = str(
            row.get("mkey")
            or row.get("ticker")
            or row.get("decision_id")
            or id(row)
        )
        rows_by_market.setdefault(mkey, []).append(row)

    cells_by_half: Dict[float, Dict[str, Dict[str, Any]]] = {
        hv: {} for hv, _half in half_specs
    }
    for mkey, mrows in rows_by_market.items():
        decay_plans = {}
        for hv, half in half_specs:
            decay_cache: Dict[float, float] = {}
            decays = []
            for r in mrows:
                settled_at = float(r.get("settled_at") or now)
                if settled_at not in decay_cache:
                    decay_cache[settled_at] = math.exp(
                        -half * max(0.0, now - settled_at) / 86400.0
                    )
                decays.append(decay_cache[settled_at])
            tot = sum(decays) or 1.0
            decay_plans[hv] = (decays, max(decays), tot)

        for row_idx, r in enumerate(mrows):
            entry_cents = float(r["entry_cents"])
            asset = (str(r.get("asset") or "").upper()) or "UNKNOWN"
            side = str(r.get("side") or "").lower()
            won = 1.0 if ((side == "yes") == bool(r.get("settled_yes"))) else 0.0
            ck = cell_key(asset, side, entry_cents, r.get("seconds_to_close"))
            settled_at = float(r.get("settled_at") or now)
            # Epoch membership is judged on when the candidate was
            # *decided* — the code that evaluated it — not when the market
            # happened to settle.  A pre-fix decision settling after the
            # boundary is still old-regime evidence.
            epoch_ref = float(r.get("decision_ts") or settled_at)
            post_epoch = epoch_ref >= float(epoch_ts or 0.0)
            is_recent = now - settled_at <= recent_days * 86400.0
            row_src = r.get("src")
            row_is_fill = row_src == "fill"
            row_has_observed_fill = r.get("fill_px_cents") is not None

            for hv, _half in half_specs:
                decays, mweight, tot = decay_plans[hv]
                dec = decays[row_idx]
                rw = dec * mweight / tot
                cells = cells_by_half[hv]
                c = cells.setdefault(
                    ck,
                    {"w": 0.0, "l": 0.0, "n_eff": 0.0, "n_raw": 0,
                     "_markets": set(), "entry_wsum": 0.0,
                     "recent_w": 0.0, "recent_l": 0.0, "recent_n": 0,
                     "n_veto": 0, "n_fill": 0, "n_observed_fill": 0,
                     "w_post": 0.0, "l_post": 0.0, "n_eff_post": 0.0,
                     "n_raw_post": 0, "entry_wsum_post": 0.0,
                     "_obs_fill_markets": set()},
                )
                c["w"] += rw * won
                c["l"] += rw * (1.0 - won)
                c["n_eff"] += rw
                c["n_raw"] += 1
                if row_src == "veto":
                    c["n_veto"] += 1
                elif row_is_fill:
                    c["n_fill"] += 1
                    # 'fill' rows are settled ENTER decisions; only those
                    # with an actual_fill_price_cents are observed executions
                    # -- the rest are executable-price counterfactuals
                    # (see evidence_outcome_store._FILL_SQL).
                    if row_has_observed_fill:
                        c["n_observed_fill"] += 1
                        c["_obs_fill_markets"].add(mkey)
                c["_markets"].add(mkey)
                c["entry_wsum"] += rw * entry_cents
                if post_epoch:
                    c["w_post"] += rw * won
                    c["l_post"] += rw * (1.0 - won)
                    c["n_eff_post"] += rw
                    c["n_raw_post"] += 1
                    c["entry_wsum_post"] += rw * entry_cents
                if is_recent:
                    c["recent_w"] += won
                    c["recent_l"] += 1.0 - won
                    c["recent_n"] += 1

    def _finalized(cells: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        return {
            k: {
                kk: (round(vv, 4) if isinstance(vv, float) else vv)
                for kk, vv in c.items()
                if kk not in ("_markets", "_obs_fill_markets")
            } | {
                "n_markets": len(c["_markets"]),
                "n_observed_fill_markets": len(c["_obs_fill_markets"]),
            }
            for k, c in cells.items()
        }

    return {hv: _finalized(cells) for hv, cells in cells_by_half.items()}


def build_cells(
    rows: List[Dict[str, Any]],
    half_life_days: float,
    now: Optional[float] = None,
    recent_days: float = 14.0,
    epoch_ts: float = 0.0,
) -> Dict[str, Dict[str, Any]]:
    """Aggregate settled-entry rows into finest-grain cells.

    ``rows`` must carry: asset, side, ticker (or decision_id), entry_cents,
    settled_yes, settled_at, seconds_to_close.  Each row is weighted by
    exp(-ln2/H * age_days) and normalized inside its market so one ticker's
    total contribution is its newest observation's decay weight — repeated
    5-second evaluations of one market are ~1 effective sample, not n.

    Returns ``{cell_key: {w, l, n_eff, n_raw, n_markets, entry_wsum,
    recent_w, recent_l, recent_n}}``.
    """
    hv = float(half_life_days)
    return build_cells_multi(
        rows, [hv], now=now, recent_days=recent_days, epoch_ts=epoch_ts
    )[hv]


# ---------------------------------------------------------------------------
# Multi-horizon decayed-evidence report (diagnostic)
# ---------------------------------------------------------------------------

def decayed_evidence_report(
    evidence: Dict[str, Any],
    asset: str,
    side: str,
    entry_price_cents: Optional[float],
    tte_seconds: Optional[float],
    fee_frac: float = 0.0,
) -> Dict[str, Any]:
    """Per-horizon matched-cohort posterior for telemetry.

    w(d) = 2**(-d/H) is already applied at artifact build time; the artifact
    stores one cell table per half-life variant (H=7 responsive view,
    H=21 stable view).  This report re-aggregates the finest-grain cohort
    (asset x side x price-bucket x TTE-bucket) under each variant so a
    soft-override record can show whether the recent regime agrees with the
    stable prior.  ``*_raw`` columns are the undecayed observation counts —
    the full-history diagnostic view.

    Diagnostic only: a drifted hard block is an operator-review item, never
    an auto-downgrade — ``drift_score`` informs review, it does not flip a
    MATCHING_TOXIC_CELL into a soft verdict.
    """
    variants = evidence.get("cells")
    if not isinstance(variants, dict) or not variants:
        return {}
    pb = price_bucket(entry_price_cents)
    tb = tte_bucket(tte_seconds)
    out: Dict[str, Any] = {}
    for hkey in ("7", "21"):
        sub = variants.get(hkey)
        if not isinstance(sub, dict):
            continue
        agg = aggregate_at_level(
            sub, asset, side, pb, tb, _HIERARCHY[0][1]
        )
        # Leave-one-out parent = asset x side level minus the exact cohort.
        broad = aggregate_at_level(
            sub, asset, side, pb, tb, ("asset", "side")
        ).minus(agg)
        alpha, bet, mean, lcb = _posterior(
            agg, broad,
            ref_cost_frac=(
                float(entry_price_cents) / 100.0
                if entry_price_cents is not None
                else None
            ),
        )
        out[f"h{hkey}_n_eff"] = round(agg.n_eff, 3)
        out[f"h{hkey}_n_raw"] = agg.n_raw
        out[f"h{hkey}_wr"] = round(mean, 4)
        out[f"h{hkey}_lcb_wr"] = round(lcb, 4)
        if entry_price_cents is not None:
            out[f"h{hkey}_lcb_ev_cents"] = round(
                (lcb - float(entry_price_cents) / 100.0 - float(fee_frac))
                * 100.0,
                3,
            )
    # User-facing aliases: historical = stable (H21) view, recent = H7.
    if "h21_n_eff" in out:
        out["historical_prior_n_eff"] = out["h21_n_eff"]
        out["historical_lcb"] = out.get("h21_lcb_ev_cents")
    if "h7_n_eff" in out:
        out["recent_n_eff"] = out["h7_n_eff"]
        out["recent_lcb"] = out.get("h7_lcb_ev_cents")
    if out.get("recent_lcb") is not None and out.get("historical_lcb") is not None:
        out["drift_score"] = round(out["recent_lcb"] - out["historical_lcb"], 3)
    return out


# ---------------------------------------------------------------------------
# Escape-lane daily cap (durable one-line counter)
# ---------------------------------------------------------------------------

def escape_fills_today(path: Optional[str] = None, now: Optional[float] = None) -> int:
    """Escape-lane submissions recorded for the current UTC day."""
    now = time.time() if now is None else float(now)
    day = datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()
    try:
        from utils.durable_paths import load_json_doc_cached
        rec = load_json_doc_cached(path or escape_state_path())
        if rec.get("date") == day:
            return int(rec.get("count") or 0)
    except Exception:
        pass
    return 0


def escape_cap_remaining(path: Optional[str] = None, now: Optional[float] = None) -> int:
    return max(0, escape_daily_max() - escape_fills_today(path, now))


def record_escape_submission(
    path: Optional[str] = None, now: Optional[float] = None
) -> int:
    """Increment today's escape-lane submission counter; returns new count.

    Atomic-enough for a single writer: read-modify-write under a small tmp
    rename.  Counting submissions (not fills) is the stricter bound; a
    post-only order that never fills still consumes the slot.
    """
    now = time.time() if now is None else float(now)
    p = path or escape_state_path()
    day = datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()
    count = escape_fills_today(p, now) + 1
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps({"date": day, "count": count}))
        os.replace(tmp, p)
        from utils.durable_paths import update_json_doc_cache
        update_json_doc_cache(p, {"date": day, "count": count})
    except Exception:
        pass
    return count


# ---------------------------------------------------------------------------
# Toxic-cell rehabilitation probes (per-cell cooldown, durable)
# ---------------------------------------------------------------------------

def _rehab_state(path: Optional[str] = None) -> Dict[str, float]:
    try:
        from utils.durable_paths import load_json_doc_cached
        rec = load_json_doc_cached(path or rehab_state_path())
        if isinstance(rec, dict):
            return {
                str(k): float(v)
                for k, v in rec.get("cells", {}).items()
                if isinstance(v, (int, float))
            }
    except Exception:
        pass
    return {}


def _rehab_probe_due(
    cell_key: str,
    level: str,
    now: float,
    path: Optional[str] = None,
) -> bool:
    """True when this cell has not consumed a rehab probe inside the
    configured cooldown.  Missing/corrupt state defaults to *due* — the
    probe is exploration, worst case it spends one bounded escape slot."""
    last = _rehab_state(path).get(f"{level}|{cell_key}")
    return last is None or (float(now) - last) >= rehab_probe_interval_s()


def _record_rehab_probe(
    cell_key: str,
    level: str,
    now: Optional[float] = None,
    path: Optional[str] = None,
) -> None:
    now = time.time() if now is None else float(now)
    p = path or rehab_state_path()
    rec = _rehab_state(p)
    rec[f"{level}|{cell_key}"] = float(now)
    # Bound the map: drop entries beyond 30d so the file cannot grow with
    # the number of distinct cells ever seen.
    cutoff = float(now) - 30.0 * 86400.0
    rec = {k: v for k, v in rec.items() if v >= cutoff}
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps({"cells": rec}))
        os.replace(tmp, p)
        from utils.durable_paths import update_json_doc_cache
        update_json_doc_cache(p, {"cells": rec})
    except Exception:
        pass
