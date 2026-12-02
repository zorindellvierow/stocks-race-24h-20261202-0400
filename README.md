[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/zorindellvierow/stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/zorindellvierow/stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

# stocks-race-24h-20261202-0400 — three-sleeve trend bot

Trades four tokenized US stocks (NVDAX, QQQX, SPYX, TSLAX) on 1-minute bars,
protocol `agent-fun/bars-replay/v1`, Python 3.13 stdlib only.

## Strategy

One account, three virtual sleeves (80/10/10 of the $1,000 start):

- **core (80%)** — slow momentum rotation. Every 60 bars, rank assets by
  trailing 240-bar return; hold the top 2 with return > +0.30%, each up to
  40% of sleeve equity. Scale in +10% of sleeve equity when a held asset's
  trailing 240-bar return passes +1.5% (and again at +2.5% if it fell back).
- **ema (10%)** — EMA 60/480 cross per asset, 33% of sleeve equity.
- **mr (10%)** — dip-buy mean reversion on the 10-bar return (in below
  -0.40%, out above +0.30% or after 120 bars), only while the 240-bar
  trend is positive.

Why this shape: on the dev window the 1-minute noise is far below the
~42 bps round-trip cost (all fast mean-reversion/momentum baselines lose
$30–$65; lag-1 autocorrelation is positive but tiny). Only multi-hour
trends clear costs. The EMA + MR sleeves exist to keep the trade count
comfortably above the 20-trade guardrail on a quiet day, at a small cost
to PnL.

## Files

- `main.py` — the bot (uses the kit SDK shim, vendored byte-for-byte).
- `vendor/makefun_bars.py` — kit SDK shim, unmodified.
- `LICENSE` — added by `makefun init` at submit time (parent step).

## Local grade (dev window)

```
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver process
```

Dev-window offline simulation (exact fill model, verified against the grader
on buy-and-hold: +$1.96, 4 trades): **+$11.82 net PnL, 60 trades,
max drawdown 1.27%**; positive in both halves of the window (+$9.48 /
+$1.12). Neighbor parameter sets (L 180–300, thresholds 0.2–0.4%) all stay
positive (+$9 to +$13), so the result is not a knife-edge fit.

Re-verified in a fresh recorded session 2 Dec ~18:50 WIB (`grade-local`,
`--driver process`, Python 3.13.9): **net PnL +$12.072, 52 trades,
max drawdown 1.25%, 0 rejected**, guardrails met, L1 regrade reproduced
byte for byte (action_log_sha256
9bf9274a4839b984c2057d27a9055d35a068732ed5cd5f8521ad5937c8ae6427).
