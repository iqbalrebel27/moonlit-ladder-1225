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
fast cuts on stop/flow-flip/creator-sell/reclaim failure, a drawdown
brake, late-window guardrail urgency, and end-of-window flattening.

Run: `python3 main.py` (reads protocol messages on stdin).
