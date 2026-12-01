# BTC Scalp Race 4h — sliced dip-swing bot

[![make.fun](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/competitions/btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/janiyabautista613/btc-scalp-race-4h/rank.svg)](https://make.fun/competitions/btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/janiyabautista613/btc-scalp-race-4h/reward.svg)](https://make.fun/competitions/btc-race-4h-20261201-1000)

Entry for the [make.fun](https://make.fun/competitions/btc-race-4h-20261201-1000) bounty
**BTC scalp race on 1-minute bars** — $100, 50 places paid. A trading bot
for Coinbase Wrapped BTC (cbBTC) on 1-minute bars, simulation only with
$1,000 of paper USDC. It must make money on the frozen 24-hour dev window,
make at least 20 trades, and keep max drawdown under 25% on the 4-hour
live race.

## How it works

`main.py` (Python 3.13, standard library only, deterministic, no network,
no clock) speaks `agent-fun/bars-replay/v1` through the vendored SDK shim
in `vendor/` and trades one symbol, CBBTC, long only:

- **Core — sliced big-dip swing.** Buys when the close dips 180 bps below
  the rolling 240-bar high, taking 85% of equity in $150 slices (one per
  bar), and sells at +250 bps or −250 bps, sliced back out $150 per bar.
  This rides the day's big dip and recovery — the only move large enough
  to beat the ~26 bps full-size round-trip cost.
- **Small slice — churn + pacer.** A $110 slice that buys either on a
  small dip (close 10 bps below the 10-bar mean, sells at +40/−40 bps or
  after 15 bars) or, when no trade has filled in the last 12 bars, on the
  clock (sells after 6 bars). The pacer guarantees about 24 trades per
  240 bars even in a dead-flat market, so the 20-trade guardrail holds in
  any regime. The $110 size keeps a sold slice above the $100 minimum
  notional after fees, slippage and impact.
- **No dust wedge.** The core exit always sells the whole remaining core
  quantity on its last slice, and a sub-$100 core remainder is flushed by
  selling the entire position (which empties it, so the minimum notional
  does not apply). The Nov 29 bot wedged in "exiting" for ~720 bars on a
  $6.46 remainder; this one cannot.

## Local grade

Graded locally against the frozen 24-hour dev window with the kit's own
fill math (4 bps fee, 2 bps slippage, constant-product impact):

- **New dev window (btc-race-4h-20261201-1000): net PnL +$6.73, 170 trades,
  max drawdown 2.29%, worst sliding 240-bar window 23 trades, 0 rejects.**
- Same parameters on the Nov 29 dev window: +$7.11, 156 trades.
- Synthetic stress windows (flat, steady rise/fall, dip-then-flat,
  random walks) all clear 20 trades and the 25% drawdown cap.

Full tuning log in `tuning.csv`. Runtime ~0.3 s for the 1,440-bar dev
window (think budget 1,800 s), deterministic: two runs produce
byte-identical replies.
