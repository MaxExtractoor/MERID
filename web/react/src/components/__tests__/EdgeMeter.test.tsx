import { render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import { EdgeMeter } from '../agents/EdgeMeter';
import { MoneynessGauge } from '../agents/MoneynessGauge';

it('shows positive vetoed edge without implying the entry passed', () => {
  render(<EdgeMeter valueC={3.4} thresholdC={0} vetoReason="moneyness_coin_flip_no" />);
  const meter = screen.getByRole('img');
  expect(meter.parentElement).toHaveAttribute('title', expect.stringContaining('entry vetoed: moneyness_coin_flip_no'));
  expect(screen.getByText('+3.4c')).toHaveClass('text-amber-400');
  expect(meter.querySelector('rect[fill="#f59e0b"]')).not.toBeNull();
});

it('only marks a non-vetoed passing edge green', () => {
  render(<EdgeMeter valueC={3.4} thresholdC={2} />);
  expect(screen.getByText('+3.4c')).toHaveClass('text-emerald-400');
});

it('does not show the retired XRP NO price quarantine', () => {
  render(<MoneynessGauge asset="XRP" priceC={55} band={{
    noMaxC: null, noBlockedPocket: null, pinnedFavFloorC: 91,
  }} />);
  expect(screen.getByRole('img')).toHaveAccessibleName(/NO price cap off/);
  expect(screen.queryByTitle(/NO blocked/)).not.toBeInTheDocument();
});
