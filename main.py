"""Hourly SOL-universe paper bot: trend-filtered momentum with dip entries.

Protocol: agent-fun/bars-replay/v1. The harness sends a hello, then one
batch per hourly bar; orders decided on a bar fill at the next bar's open.
Only closes already seen are used. No clock, no randomness, no network:
identical input produces identical orders (the grader runs the bot twice
and requires byte-identical action logs).

Design (72 scored bars, 10,000 USDC, long only, 25% per-symbol cap,
10 bps fee + 5 bps slippage + pool impact, guardrails: >= 8 trades,
max drawdown <= 25%, and a prize needs net PnL above buy-and-hold):

* Two EMAs per symbol (9h fast, 30h slow). The slow EMA is the trend
  filter; the fast EMA marks dip/stretch.
* Every 10 bars (once 18+ bars of history exist, warm-up included) the
  universe is ranked by
      score = 0.45*z(18h return) + 0.25*z(6h return) + 0.30*dip
  where dip rewards trading below EMA9 inside an uptrend (EMA9 > EMA30)
  and penalises chasing a price stretched above EMA9. Cross-sectional
  z-scores reward relative strength, not raw beta.
* Hold the top 3 positive scores (a holding still ranked in the top 5
  with a near-zero score is kept rather than churned: in the first local
  grade, 6-bar rebalancing of 4 names paid 70 USDC of fees on a -116 USDC
  result, so turnover -- not direction -- was the main leak) that pass the trend filter (close at or
  above 99% of EMA30, or a dip with EMA9 > EMA30) and are not in free
  fall (18h return above -6%). Sizing is inverse 18h volatility,
  water-filled under a 22% per-symbol cap; total exposure scales with
  market breadth (share of symbols above EMA30) between 30% and 75%,
  because relative strength in a falling tape is a reason to hold cash,
  not a reason to be fully long.
* Between rebalances a position exits on a -6% move from its entry
  reference, on a close more than 2.5% below EMA30 (trend broken), or
  locks in a +12% gain once price falls back below EMA9. If equity drops
  8% from its peak, everything is flattened and trading cools down for
  18 bars -- far inside the 25% drawdown guardrail.
* Execution hygiene: buys only from cash in hand (sell proceeds never
  fund same-reply buys), minimum 75 USDC per buy, a buy whose estimated
  pool impact exceeds 60 bps is shrunk to fit or skipped, and every
  order carries max_slippage_bps=120. If the scored window is well
  advanced with fewer than 8 orders placed, the filters relax in stages
  so the minimum-trade guardrail is still met.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

USDC = 1_000_000            # quote units per USDC (6 decimals)
MIN_BUY = 75 * USDC
MAX_WEIGHT = 0.22           # under the 25% harness cap
MAX_SLIPPAGE_BPS = 120
MAX_IMPACT_BPS = 60
REBALANCE_EVERY = 10
MIN_HISTORY = 18
TOP_N = 3
KEEP_N = 5            # hysteresis: holdings ranked this high are kept
STOP_LOSS = 0.06
TREND_BREAK = 0.025
TAKE_PROFIT = 0.12
DD_GUARD = 0.08
COOLDOWN_BARS = 18
MIN_TRADES = 8


def _zscores(values):
    """Cross-sectional z-scores of a {symbol: value} dict (0 if degenerate)."""
    vals = list(values.values())
    if len(vals) < 2:
        return {s: 0.0 for s in values}
    mean = sum(vals) / len(vals)
    var = sum((v - mean) ** 2 for v in vals) / len(vals)
    sd = math.sqrt(var)
    if sd <= 1e-12:
        return {s: 0.0 for s in values}
    return {s: (v - mean) / sd for s, v in values.items()}


class Bot:
    def __init__(self):
        self.symbols = []
        self.closes = {}       # symbol -> [close, ...] as floats
        self.ema_fast = {}     # EMA9
        self.ema_slow = {}     # EMA30
        self.entry_ref = {}    # symbol -> close when the buy was decided
        self.pending_buy = {}  # symbol -> reference close, awaiting fill
        self.peak_equity = None
        self.cooldown_until = -1
        self.orders_placed = 0
        self.last_rebalance = -10 ** 9

    # -- state intake ----------------------------------------------------
    def on_hello(self, state):
        self.symbols = [s["symbol"] for s in state.hello["symbols"]]
        for sym in self.symbols:
            self.closes[sym] = []

    def _ingest(self, state, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym not in self.closes:
                self.closes[sym] = []
                if sym not in self.symbols:
                    self.symbols.append(sym)
            price = float(bar["c"])
            self.closes[sym].append(price)
            for store, span in ((self.ema_fast, 9), (self.ema_slow, 30)):
                alpha = 2.0 / (span + 1.0)
                prev = store.get(sym)
                store[sym] = price if prev is None else prev + alpha * (price - prev)

    # -- helpers ---------------------------------------------------------
    def _ret(self, sym, bars):
        hist = self.closes[sym]
        if len(hist) <= bars or hist[-1 - bars] <= 0:
            return None
        return hist[-1] / hist[-1 - bars] - 1.0

    def _vol(self, sym, bars=18):
        hist = self.closes[sym][-(bars + 1):]
        if len(hist) < 6:
            return 0.02
        rets = [math.log(hist[i] / hist[i - 1]) for i in range(1, len(hist))
                if hist[i] > 0 and hist[i - 1] > 0]
        if len(rets) < 5:
            return 0.02
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.002)

    def _sell(self, state, sym, orders):
        held = state.positions.get(sym)
        if held is None or held.qty <= 0:
            return
        orders.append({"side": "sell", "symbol": sym, "qty": held.qty,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        self.entry_ref.pop(sym, None)
        self.pending_buy.pop(sym, None)

    def _buy(self, state, sym, amount, cash_left, orders):
        """Append a guarded buy; return cash remaining after reserving it."""
        amount = min(amount, cash_left, state.weight_room(sym))
        if amount < MIN_BUY:
            return cash_left
        impact = state.impact_bps(sym, amount)
        if impact is not None and impact > MAX_IMPACT_BPS:
            # Impact scales ~linearly in size: shrink to the 60 bps budget.
            amount = amount * MAX_IMPACT_BPS // max(impact, 1)
            if amount < MIN_BUY:
                return cash_left
        orders.append({"side": "buy", "symbol": sym,
                       "notional_quote_units": amount,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        hist = self.closes.get(sym) or []
        if hist:
            self.pending_buy[sym] = hist[-1]
        return cash_left - amount

    # -- main decision ---------------------------------------------------
    def on_batch(self, state, batch):
        self._ingest(state, batch)
        seq = state.seq
        scored = seq - state.warmup_bars
        if state.warming_up:
            return []

        # Promote pending buys that actually filled into entry references.
        for sym in list(self.pending_buy):
            if sym in state.positions:
                self.entry_ref.setdefault(sym, self.pending_buy.pop(sym))

        if self.peak_equity is None or state.equity > self.peak_equity:
            self.peak_equity = state.equity

        orders = []

        # Portfolio drawdown guard: flatten and cool down.
        if (self.peak_equity and state.equity < self.peak_equity * (1.0 - DD_GUARD)
                and state.positions):
            for sym in sorted(state.positions):
                self._sell(state, sym, orders)
            self.cooldown_until = seq + COOLDOWN_BARS
            self.peak_equity = state.equity
            self.orders_placed += len(orders)
            return orders
        if seq < self.cooldown_until:
            return []

        # Per-position exits, checked every bar.
        exited = set()
        for sym in sorted(state.positions):
            hist = self.closes.get(sym) or []
            if not hist:
                continue
            price = hist[-1]
            ref = self.entry_ref.get(sym)
            slow = self.ema_slow.get(sym)
            fast = self.ema_fast.get(sym)
            stop = ref is not None and price < ref * (1.0 - STOP_LOSS)
            broken = slow is not None and price < slow * (1.0 - TREND_BREAK)
            lock_in = (ref is not None and fast is not None
                       and price > ref * (1.0 + TAKE_PROFIT) and price < fast)
            if stop or broken or lock_in:
                self._sell(state, sym, orders)
                exited.add(sym)

        # Rebalance on schedule, or immediately if guardrail trades lag late.
        due = (seq - self.last_rebalance >= REBALANCE_EVERY
               and all(len(self.closes.get(s, [])) >= MIN_HISTORY
                       for s in self.symbols))
        guardrail_pressure = scored >= 42 and self.orders_placed + len(orders) < MIN_TRADES
        if not due and not guardrail_pressure:
            self.orders_placed += len(orders)
            return orders
        self.last_rebalance = seq

        ranked = self._rank(scored, guardrail_pressure)
        if ranked is None:
            self.orders_placed += len(orders)
            return orders
        picks, keep, exposure = ranked
        pick_set = set(picks) | set(keep)

        # Sell holdings that fell out of the pick list (not already exited).
        for sym in sorted(state.positions):
            if sym not in pick_set and sym not in exited:
                self._sell(state, sym, orders)

        # Size picks by inverse volatility, capped, scaled by exposure.
        if picks:
            inv = {s: 1.0 / self._vol(s) for s in picks}
            total_inv = sum(inv.values())
            budget = int(state.equity * exposure)
            held_value = sum(state.value(s, state.positions[s].qty)
                             for s in picks if s in state.positions)
            cash_left = state.cash
            for sym in picks:  # best score first: it gets first claim on cash
                if sym in state.positions or sym in exited:
                    continue
                share = inv[sym] / total_inv if total_inv > 0 else 0.0
                target = int(min(budget * share, state.equity * MAX_WEIGHT))
                # Do not let early picks starve later ones beyond the budget.
                target = min(target, max(budget - held_value, 0))
                cash_left = self._buy(state, sym, target, cash_left, orders)

        self.orders_placed += len(orders)
        return orders

    def _rank(self, scored, guardrail_pressure):
        """Return (picks, exposure) or None if history is too short."""
        mom18, mom6, dip, trend_ok, breadth_hits, counted = {}, {}, {}, {}, 0, 0
        for sym in self.symbols:
            hist = self.closes.get(sym) or []
            if len(hist) < MIN_HISTORY:
                continue
            r18, r6 = self._ret(sym, 18), self._ret(sym, 6)
            if r18 is None or r6 is None:
                continue
            price, fast, slow = hist[-1], self.ema_fast[sym], self.ema_slow[sym]
            mom18[sym], mom6[sym] = r18, r6
            stretch = price / fast - 1.0
            if fast > slow:      # uptrend: reward a dip, penalise chasing
                dip[sym] = max(-1.0, min(2.0, -stretch / 0.03))
            else:                # downtrend: dip-buying is catching a knife
                dip[sym] = max(-1.0, min(0.0, -stretch / 0.03))
            trend_ok[sym] = price >= slow * 0.99 or (fast > slow and price < fast)
            counted += 1
            if price > slow:
                breadth_hits += 1
        if counted < 3:
            return None

        z18, z6 = _zscores(mom18), _zscores(mom6)
        score = {s: 0.45 * z18[s] + 0.25 * z6[s] + 0.30 * dip[s] for s in mom18}
        breadth = breadth_hits / counted
        exposure = 0.30 + 0.45 * breadth          # 30%..75% invested
        relax = guardrail_pressure or scored >= 54
        if relax:
            exposure = max(exposure, 0.45)

        ordered = sorted(score, key=lambda s: (-score[s], s))
        picks = []
        for sym in ordered:
            if len(picks) >= TOP_N:
                break
            if relax:
                # Guardrail mode: best relative names regardless of trend,
                # still refusing an outright collapse.
                if mom18[sym] > -0.12:
                    picks.append(sym)
            elif score[sym] > 0 and trend_ok[sym] and mom18[sym] > -0.06:
                picks.append(sym)
        keep = [s for s in ordered[:KEEP_N]
                if s not in picks and score[s] > -0.25]
        return picks, keep, exposure


_BOT = Bot()
makefun_bars.run(_BOT.on_batch, on_hello=_BOT.on_hello)
