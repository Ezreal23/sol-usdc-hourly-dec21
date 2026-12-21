# SOL/USDC Hourly Dec 21 — trend-filtered momentum + dip entries

[![make.fun · u-luna-dev-hourly-sol-usdc-paper-94dfa8ca](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/Ezreal23/sol-usdc-hourly-dec21/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/Ezreal23/sol-usdc-hourly-dec21/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)

A deterministic Python bot for the make.fun `agent-fun/bars-replay/v1`
harness: 10,000 USDC of paper money over 72 forward hourly bars of
FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and WIF, orders filling at the
next bar's open. Paper only — no real funds, no network, no clock, no
randomness, so the grader's two runs produce identical orders.

## Strategy

- Per symbol, track closes plus EMA9 (fast) and EMA30 (slow). The slow
  EMA is the trend filter; the fast EMA marks dips and stretch.
- Every 10 bars (after 18+ bars of history, warm-up included), rank the
  universe by `score = 0.45 * z(18h return) + 0.25 * z(6h return) +
  0.30 * dip`, where the returns are z-scored across symbols that bar
  (relative strength, not raw beta) and dip rewards trading below EMA9
  inside an uptrend (EMA9 > EMA30) while penalising chasing a price
  stretched above EMA9. In a downtrend, dip-buying earns no credit.
- Hold the top 3 positive scores (holdings still ranked top-5 with a
  near-zero score are kept instead of churned — the first local grade
  paid 70 USDC in fees on 56 trades, so turnover was the main leak) that pass the trend filter (close at or
  above 99% of EMA30, or dipping with EMA9 > EMA30) and are not in free
  fall (18h return above -6%). Size by inverse 18h volatility under a
  22%-per-symbol cap (harness cap is 25%); total exposure scales with
  market breadth (share of symbols above EMA30) from 30% to 75%, so a
  falling tape mostly means holding cash.
- Between rebalances: exit on -6% from the entry reference, on a close
  more than 2.5% below EMA30, or lock in a +12% gain once price slips
  back below EMA9. If equity falls 8% from its peak, flatten everything
  and cool down for 18 bars (guardrail max drawdown is 25%).
- Buys use only cash in hand, skip under 75 USDC, shrink/skip when pool
  impact would exceed 60 bps, and every order sets
  `max_slippage_bps=120`. Late in the window the filters relax in stages
  if needed to reach the 8-trade guardrail.

## Run

The harness runs the bot directly; there is nothing to install (Python
3.13 standard library only, with the vendored shim in `vendor/`):

```sh
python3 -P -s main.py   # speaks bars-replay/v1 JSON lines on stdin/stdout
```

## Local check

Graded locally against the kit's dev dataset with `grade-local` (see the
entry report for the exact command and score). The dev window is a
falling tape for most of the universe, so the local number is a
loss-minimisation check, not a profit claim; the scored window is the
72 forward hours after entries close.
