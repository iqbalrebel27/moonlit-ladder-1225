# Moonlit Let-Run Ladder

[![make.fun · u-luna-dev-clean-pump-fun-6h-paper-trading-02211280](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![rank](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/iqbalrebel27/moonlit-ladder-1225/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![reward](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/iqbalrebel27/moonlit-ladder-1225/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)

Deterministic stdlib-only paper trader for the pumpfun-replay/v2 harness
(hello/batch/orders over JSON lines, 10 SOL paper capital).

Strategy: crowd-dip ladder press. Wider entries (11+ unique buyers,
low concentration, buy-flow ratio >= 1.25, reserve 7-82 SOL, price
near flow VWAP; pullback-reclaim, crowd-dip reclaim, or fresh
momentum) with scout probes at a 0.95%-of-reserve per-order cap, and
a two-sided ladder of up to 40 adds per mint: strength adds while
green with surging flow, dip adds only on mints already proven green
(including harvest-rebuy after a bank), per-mint exposure up to
85-95% of equity for a proven winner and ~25% unproven. Large banks
near +90% (35%) / +200% (30%) / +350% (30%) / +600% (35%), trailing
keep ~80-82% of peak price after a big green peak, fast slot
recycling for stale non-winners, cuts on stop/reserve
collapse/creator sell/flow flip, and a drawdown brake (size half
past 18%, no new probes past 30%).
Breadth is a separate sleeve, unchanged from the compliant version:
from 5% of the window, completed round trips plus open quota probes are
paced against a front-loaded curve to 27 distinct mints, and fixed
0.03 SOL quota probes (max 3 open, no adds, exit +8%/-7%/240 slots,
0.9 SOL cumulative cap) cycle through moderately screened fresh mints
(reserve 10-80, 7+ buyers, top <=30%, creator <=20%, net flow >= -0.1
SOL), stopping for good at 27 round trips. While pace deficit exceeds
2, main probes hold at most 3 of 5 slots, reserving 2 for the sleeve.
End-of-window flattening closes everything.

Run: `python3 main.py` (reads protocol messages on stdin).
