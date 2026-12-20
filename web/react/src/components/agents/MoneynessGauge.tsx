/**
 * MoneynessGauge — 0–100¢ own-side entry-price landscape for one asset.
 *
 * The track is always the price of the side being evaluated:
 * Bands are provided by the server's resolved policy, not historical UI
 * defaults. No cap means other entry gates still apply.
 * The live contract price is a marker on the track. All regions carry
 * title tooltips describing the underlying band rule.
 */

import { memo, useMemo } from 'react';
import type { AssetSymbol, MoneynessBand } from '../../agents/types';
import { clamp, cx, fmtCents, numOr } from '../../agents/format';

interface Zone {
  lo: number;
  hi: number;
  color: string;
  label: string;
}

interface MoneynessGaugeProps {
  asset: AssetSymbol;
  band?: MoneynessBand;
  /** Live own-side price in cents (YES mid or held-side price). */
  priceC?: number;
  /** Side context for the marker tooltip. */
  side?: 'yes' | 'no';
  compact?: boolean;
  className?: string;
}

export const MoneynessGauge = memo(function MoneynessGauge({
  asset,
  band,
  priceC,
  side,
  compact = false,
  className = '',
}: MoneynessGaugeProps) {
  const zones = useMemo<Zone[]>(() => {
    const z: Zone[] = [];
    const cap = band?.noMaxC;
    const pocket = band?.noBlockedPocket;
    if (cap != null) {
      const allowedSegments: Array<[number, number]> = pocket
        ? [[0, Math.min(pocket[0], cap)], [Math.min(pocket[1], cap), cap]]
        : [[0, cap]];
      for (const [lo, hi] of allowedSegments) {
        if (hi - lo > 0.4) {
          z.push({ lo, hi, color: 'rgba(16,185,129,0.35)', label: `NO cap permits ${lo}-${hi}c (other gates apply)` });
        }
      }
      if (pocket) {
        z.push({ lo: pocket[0], hi: pocket[1], color: 'rgba(239,68,68,0.4)', label: `NO blocked pocket ${pocket[0]}-${pocket[1]}c` });
      }
      if (cap < 100) {
        z.push({ lo: cap, hi: 100, color: 'rgba(239,68,68,0.22)', label: `NO blocked >${cap}c` });
      }
    }
    if (band?.pinnedFavFloorC != null) {
      z.push({ lo: band.pinnedFavFloorC, hi: 100, color: 'rgba(59,130,246,0.35)', label: `pinned-fav lane: own-side >=${band.pinnedFavFloorC}c (lane gates still apply)` });
    }
    return z;
  }, [band]);

  const price = numOr(priceC);
  const markerPct = price != null ? clamp(price, 0, 100) : null;
  const pinnedZone = band?.pinnedFavFloorC != null ? zones[zones.length - 1] : null;

  return (
    <div className={cx('w-full', className)}>
      <div
        className="relative w-full rounded border border-slate-700/60 bg-slate-900/80 overflow-visible"
        style={{ height: compact ? 10 : 14 }}
        role="img"
        aria-label={`${asset} own-side moneyness bands: ${band ? band.noMaxC == null ? 'NO price cap off' : `NO cap ${band.noMaxC}c` : 'band data unavailable'}${band?.noBlockedPocket ? `, blocked pocket ${band.noBlockedPocket[0]}-${band.noBlockedPocket[1]}c` : ''}${band?.pinnedFavFloorC != null ? `, pinned-fav lane >=${band.pinnedFavFloorC}c` : ''}${price != null ? `, price ${price}c` : ''}`}
      >
        {/* base zones */}
        {zones.slice(0, -1).map((z) => (
          <div
            key={z.label}
            className="absolute top-0 bottom-0 first:rounded-l last:rounded-r"
            style={{ left: `${z.lo}%`, width: `${Math.max(0, z.hi - z.lo)}%`, backgroundColor: z.color }}
            title={z.label}
          />
        ))}
        {/* pinned-fav maker strip (top half overlay) */}
        {pinnedZone && (
          <div
            className="absolute top-0 rounded-r"
            style={{
              left: `${pinnedZone.lo}%`,
              width: `${100 - pinnedZone.lo}%`,
              height: '45%',
              backgroundColor: pinnedZone.color,
              borderBottom: '1px solid rgba(59,130,246,0.7)',
            }}
            title={pinnedZone.label}
          />
        )}
        {/* tick marks at band edges */}
        {[band?.noMaxC, ...(band?.noBlockedPocket ?? []), band?.pinnedFavFloorC].filter((x): x is number => x != null).map((x) => (
          <div
            key={`tick-${x}`}
            className="absolute top-0 bottom-0 w-px bg-slate-500/70"
            style={{ left: `${clamp(x, 0, 100)}%` }}
            aria-hidden="true"
          />
        ))}
        {/* live price marker */}
        {markerPct != null && (
          <div
            className="absolute"
            style={{ left: `${markerPct}%`, top: -3, bottom: -3 }}
            title={`live price ${price}c${side ? ` (${side.toUpperCase()} side)` : ''}`}
          >
            <div className="w-0.5 h-full bg-white rounded shadow-[0_0_6px_rgba(255,255,255,0.8)]" />
          </div>
        )}
        {markerPct == null && (
          <div className="absolute inset-0 flex items-center justify-center">
            <span className="text-[8px] text-slate-600">price n/a</span>
          </div>
        )}
      </div>
      {!compact && (
        <div className="flex items-center justify-between mt-1 text-[9px] text-slate-500 tabular-nums">
          <span className="text-emerald-400/80">{!band ? 'bands unavailable' : band.noMaxC == null ? 'NO price cap off' : `NO cap \u2264${band.noMaxC}c`}</span>
          {band?.noBlockedPocket && (
            <span className="text-red-400/80">{band.noBlockedPocket[0]}-{band.noBlockedPocket[1]}c blocked</span>
          )}
          {band?.pinnedFavFloorC != null && <span className="text-blue-400/80">pin-fav &ge;{band.pinnedFavFloorC}c</span>}
        </div>
      )}
      {compact && price != null && (
        <div className="sr-only">price {fmtCents(price)}</div>
      )}
    </div>
  );
});

export default MoneynessGauge;
