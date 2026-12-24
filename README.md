# Moonlit Let-Run Ladder

[![make.fun · u-luna-dev-clean-pump-fun-6h-paper-trading-02211280](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![rank](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/iqbalrebel27/moonlit-ladder-1225/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![reward](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/iqbalrebel27/moonlit-ladder-1225/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)

Deterministic stdlib-only paper trader for the pumpfun-replay/v2 harness
(hello/batch/orders over JSON lines, 10 SOL paper capital).

Strategy: confirmed-momentum reclaim entries (broad unique buyers, low
concentration, buy-flow dominance, price above flow VWAP, pullback then
reclaim), earned adds only while a position is green, small profit banks
at +80%/+180%/+360% with the remainder let run under a trailing stop,
fast cuts on stop/flow-flip/creator-sell/reclaim failure, and a drawdown
brake. The main gate is never loosened. Breadth is a separate sleeve:
from 5% of the window, completed round trips plus open quota probes are
paced against a front-loaded curve to 27 distinct mints, and fixed
0.03 SOL quota probes (max 3 open, no adds, exit +8%/-7%/240 slots,
0.9 SOL cumulative cap) cycle through moderately screened fresh mints
(reserve 10-80, 7+ buyers, top <=30%, creator <=20%, net flow >= -0.1
SOL), stopping for good at 27 round trips. While pace deficit exceeds
2, main probes hold at most 3 of 5 slots, reserving 2 for the sleeve.
End-of-window flattening closes everything.

Run: `python3 main.py` (reads protocol messages on stdin).
