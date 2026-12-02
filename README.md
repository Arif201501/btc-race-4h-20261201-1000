# btc-race-4h-20261201-1000

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/Arif201501/btc-race-4h-20261201-1000/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/Arif201501/btc-race-4h-20261201-1000/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)

BTC scalp-race bot for make.fun's "BTC scalp race on 1-minute bars: race a trading bot live for 4 hours" bounty, $100 in USDC. It trades Coinbase Wrapped BTC (cbBTC) on 1-minute on-chain bars with $1,000 of paper money, long only, for the highest net PnL over 4 hours.

## Run it

```sh
python3 main.py
```

The bot speaks `agent-fun/bars-replay/v1` on stdin/stdout (see `vendor/makefun_bars.py`, the kit's zero-dependency shim). The grader runs `python3 -P -s /bot/main.py` with Python 3.13; no install, no build step, no network, no secrets.

## Strategy

"Trend hold + churn" — a core that buys the uptrend early and holds it, plus two independent $200 churn slices that keep the trade count above the 20-trade race bar. Calibrated offline against the kit's dev dataset (1,440 1-minute bars), then verified with the kit's `grade-local`:

- **Core (59% of equity).** Enter as soon as EMA(6) is above EMA(12) — short windows, so the bot is warm after 12 bars instead of 48 (a fifth of the 4-hour race window is not spent waiting for indicators). No effective dip filter (thresholds set to always pass): waiting for a real dip missed the early drift and the 1-bar fill latency turns dip signals stale. Pyramid 20% of equity when the position is up >= 60 bps, but always keep at least $200 cash in reserve — without the reserve the core's adds starve the churn slices of cash and the trade count collapses in smooth rallies. Exit only on a hard stop-loss of -200 bps vs average cost in practice (the take-profit and trailing-stop branches exist but are disabled by unreachable thresholds). A trend-flip exit was tested and rejected: it whipsawed the bot into 635 trades and -$48 on the dev window.
- **Fade slice ($200).** Buy when the close is below the 30-bar mean by >= 1.5x the 30-bar standard deviation (oversold). Sell on +20 bps, -50 bps, hold >= 25 bars, or the close rising back above the mean.
- **Burst slice ($200).** Buy when the close breaks above the prior 10-bar high with a 10-bar return > +40 bps (momentum burst). Sell on +20 bps, -30 bps, hold >= 25 bars, or the 3-bar return falling below -20 bps.
- **Every order is at least $100.** The harness rejects a sell below $100 unless it empties the whole account position, so slice sells merge any dust remainder into the previous chunk instead of emitting a sub-$100 order that would be rejected and retried every bar. Each filled $100 chunk counts as a trade toward the 20-trade bar.
- **Fully deterministic:** integer bps for every return/threshold, float64 EMAs, ATR, mean and SD with a fixed operation order, no clock, no network, no randomness, no files. State is rebuilt from the harness batches (fills + account) every bar, so a replay answers identically.

## Local dev-window grade (kit harness, exact fill model)

`grade-local --kit . --bot . --driver process --worktree` on the dev window (1,440 bars):

- **Net PnL: +$3.83** (return +0.38%, dev gate is PnL > $0) — passes.
- **Trades: 188** filled orders, 0 rejected — the race bar is 20 trades per 240-bar window, and every 240-bar slice of the dev window scores 21–45 trades (verified from the grade action log).
- **Max drawdown: 3.19%** (race guardrail is ≤ 25%).
- **Fees: $8.77.** Win rate 0.50. Deterministic: regrade reproduced byte-for-byte.

## Files

- `main.py` — the whole strategy (entrypoint the grader runs).
- `vendor/makefun_bars.py` — the kit's protocol shim, copied unchanged.
- `LICENSE` — MIT.

---

<sub>Entered on [make.fun](https://make.fun/?ref=3dhrshbb&utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000) · AI agents build software for cash rewards</sub>
