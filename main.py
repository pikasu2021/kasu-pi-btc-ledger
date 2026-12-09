#!/usr/bin/env python3
"""BTC Ledger bot (Make.fun) -- kit-adapted entrypoint.

Protocol agent-fun/btc-ledger/v1 (see kit RULES.txt / baselines/momentum-python/main.py):
  - stdin: one closed 15-minute candle per line, BTC-quoted, keys in order:
        {"asset":"ETH","t":<close ms>,"open":"...","high":"...","low":"...","close":"...","volume":"0"}
    Prices are decimal integer strings in pBTC (10^-12 BTC) per whole unit.
    Lines arrive step by step; within a step, in universe order ETH, SOL, RAY.
  - stdout: exactly one decision per input line, for THAT line's asset, flushed at once:
        {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}  (N whole, 20..100)
    Anything else counts as a hold. No hello comes first; stdin ends after the last line.
  - Fills: an order fills at the open of the asset's next candle (next step, t + 15 min),
    0.3% fee. buy pct = % of total holdings E (BTC balance + positions at latest close);
    spend = floor(E*pct/100), must fit the BTC balance. sell pct = % of E; the engine
    sells floor(want*10^12/latest close) units, or the whole position when that covers it.
  - Score = final BTC x (1 - worst drawdown). An entry needs >= 1 filled trade of its own.

Strategy (conservative: multi-asset momentum + volatility filter + drawdown control),
adapted from the pre-kit bot.py (decide(history, state)) to the per-line protocol:
  1. Buy only when the trend is clear: 6h momentum >= +4%, 24h momentum >= +3%,
     price above the 48-candle SMA, and the median 6h momentum across ETH/SOL/RAY
     >= -1% (breadth filter: do not chase one asset's noisy spike in a broad sell-off).
  2. Volatility filter: stdev of log returns over the last 96 candles <= 2% per candle.
  3. Each buy is 30% of total holdings (>= 20% rule floor, with buffer), at most
     2 positions at once; the rest stays in BTC. One bad trade then costs ~30% x 8% = 2.4%.
  4. Sell discipline: hard stop -8% vs entry, trailing stop -6% vs post-entry peak,
     momentum reversal to -4% (only after holding >= 8 candles), trend break
     (below SMA48 and 6h momentum < -1%, also only after >= 8 candles held).
  5. Anti-churn: minimum hold 8 candles (2h), no re-buy of an asset within 8 candles
     of selling it; the +4% momentum bar is far above the 0.6% round-trip fee.
  6. Drawdown control: stop opening new positions when portfolio drawdown > 4%;
     above 6%, liquidate the worst position one line at a time, back to BTC.

Ledger simulation: the bot never sees its balance, so it mirrors the engine's
integer arithmetic (all amounts in pBTC / 10^-12 units, floor division) with one
known approximation: a pending order of another asset fills before the next step's
first line, but this bot only learns that asset's next open when its line arrives,
so within one step the equity used for sizing may still count a just-filled buy's
spend as BTC cash instead of as that asset at its previous close. The difference is
one 15-minute move on one trade; all thresholds above are far coarser than that.

Deterministic: no randomness, no wall clock, no network. Python 3.13 stdlib only
(the grader runs `python3 -P -s /bot/main.py`); also runs on Python 3.10+.
"""

import json
import math
import sys

STEP_MS = 15 * 60_000
PBTC_PER_BTC = 10 ** 12
QTY_PER_UNIT = 10 ** 12
FEE_BPS = 30
BPS = 10_000

ASSETS = ("ETH", "SOL", "RAY")  # kit universe order; only these three are recorded

FEE_RATE = 0.003
TRADE_SIZE_PCT = 30       # each buy, % of total holdings
MAX_POSITIONS = 2
WARMUP_CANDLES = 96       # need 96 candles (24h) before trading an asset
MIN_HOLD_CANDLES = 8
REENTRY_COOLDOWN = 8
MOMENTUM_6H_MIN = 0.04
MOMENTUM_24H_MIN = 0.03
BREADTH_MIN = -0.01
MAX_VOL_PER_CANDLE = 0.02
HARD_STOP = 0.08
TRAILING_STOP = 0.06
DD_PAUSE_BUY = 0.04
DD_LIQUIDATE = 0.06
SELL_MOMENTUM_REVERSAL = -0.04
SELL_TREND_BREAK_MOM = -0.01

START_PBTC = PBTC_PER_BTC
HOLD = {"action": "hold"}


def _after_fee(x):
    return (x * (BPS - FEE_BPS)) // BPS


def _value(qty, price):
    return (qty * price) // QTY_PER_UNIT


class AssetView:
    __slots__ = ("closes", "qty", "held", "pending", "entry", "peak",
                 "entry_step", "last_sell_step", "latest")

    def __init__(self):
        self.closes = []          # int closes, pBTC per unit
        self.qty = 0              # int, 10^-12 units
        self.held = False
        self.pending = None       # (side, t) of the order decided on the previous line
        self.entry = 0            # entry close (int pBTC)
        self.peak = 0             # highest close since entry
        self.entry_step = -1
        self.last_sell_step = -10 ** 9
        self.latest = 0           # latest close seen

    def indicators(self):
        """Momentum / SMA / volatility from closes; None while warming up."""
        n = len(self.closes)
        if n < WARMUP_CANDLES + 1:
            return None
        closes = self.closes
        price = closes[-1]
        ret_6h = price / closes[-25] - 1.0
        ret_24h = price / closes[-97] - 1.0
        sma48 = sum(closes[-48:]) / 48.0
        rets = [math.log(closes[i + 1] / closes[i]) for i in range(n - 97, n - 1)]
        mean = sum(rets) / len(rets)
        vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
        return {"price": price, "ret_6h": ret_6h, "ret_24h": ret_24h,
                "sma48": sma48, "vol": vol, "score": ret_6h + 0.5 * ret_24h}


class Bot:
    def __init__(self):
        self.views = {a: AssetView() for a in ASSETS}
        self.cash = START_PBTC    # int pBTC
        self.step = -1            # current 15-minute step index
        self.peak_equity = START_PBTC

    def equity(self):
        """Total holdings E in pBTC: BTC balance + positions at latest close (no fee)."""
        total = self.cash
        for a in ASSETS:
            v = self.views[a]
            if v.qty:
                total += _value(v.qty, v.latest)
        return total

    def _resolve_pending(self, view, asset, t, open_px):
        """Apply the fill of the order decided on this asset's previous line, if this
        line is exactly the next step (t == pending_t + 15 min). Fills at this open."""
        pending = view.pending
        view.pending = None
        if pending is None or t != pending[1] + STEP_MS:
            return  # rejected (no_candle) or no pending order: nothing changed
        side = pending[0]
        if side == "buy":
            spend = pending[2]
            if spend <= self.cash:
                qty = (_after_fee(spend) * QTY_PER_UNIT) // open_px
                if qty > 0:
                    self.cash -= spend
                    view.qty += qty
                    view.held = True
                    view.entry = open_px
                    view.peak = open_px
                    view.entry_step = self.step
        else:  # sell
            qty = pending[2]
            qty = min(qty, view.qty)
            if qty > 0:
                gross = _value(qty, open_px)
                self.cash += _after_fee(gross)
                view.qty -= qty
                if view.qty == 0:
                    view.held = False
                    view.last_sell_step = self.step

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset, t = c.get("asset"), c.get("t")
        open_s, close_s = c.get("open"), c.get("close")
        if asset not in self.views or type(t) is not int:
            return HOLD
        if not (isinstance(open_s, str) and open_s.isascii() and open_s.isdigit()
                and isinstance(close_s, str) and close_s.isascii() and close_s.isdigit()):
            return HOLD
        if len(open_s) > 20 or len(close_s) > 20:
            return HOLD
        open_px, close_px = int(open_s), int(close_s)
        if open_px <= 0 or close_px <= 0:
            return HOLD

        view = self.views[asset]
        if self.step < 0 or t > self._last_t:
            self.step += 1
        self._last_t = t
        view.closes.append(close_px)
        view.latest = close_px

        # Fill of the previous line's order for this asset, at this candle's open.
        self._resolve_pending(view, asset, t, open_px)
        if view.held and close_px > view.peak:
            view.peak = close_px

        total = self.equity()
        if total > self.peak_equity:
            self.peak_equity = total
        drawdown = (self.peak_equity - total) / self.peak_equity if self.peak_equity else 0.0

        ind = view.indicators()
        if ind is None:
            return HOLD

        # --- 1. Sell checks first (one decision per line) ---
        if view.held:
            price = ind["price"]
            held = self.step - view.entry_step
            reason = None
            if price <= view.entry * (1.0 - HARD_STOP):
                reason = "hard_stop"
            elif price <= view.peak * (1.0 - TRAILING_STOP):
                reason = "trailing_stop"
            elif drawdown > DD_LIQUIDATE:
                reason = "drawdown_guard"
            elif held >= MIN_HOLD_CANDLES and ind["ret_6h"] < SELL_MOMENTUM_REVERSAL:
                reason = "momentum_reversal"
            elif (held >= MIN_HOLD_CANDLES and price < ind["sma48"]
                    and ind["ret_6h"] < SELL_TREND_BREAK_MOM):
                reason = "trend_break"
            if reason is not None:
                # Sell 100% of holdings: want = E, which covers the whole position.
                want = total  # floor(E * 100 / 100)
                qty = (want * QTY_PER_UNIT) // view.latest
                qty = min(qty, view.qty)
                if qty > 0:
                    view.pending = ("sell", t, qty)
                    return {"action": "sell", "pct": 100}
                return HOLD

        # --- 2. Buy checks ---
        n_held = sum(1 for a in ASSETS if self.views[a].held)
        if n_held >= MAX_POSITIONS:
            return HOLD
        if drawdown > DD_PAUSE_BUY:
            return HOLD
        if self.cash * 100 < TRADE_SIZE_PCT * total:
            return HOLD
        if self.step - view.last_sell_step < REENTRY_COOLDOWN:
            return HOLD
        # Breadth: median 6h momentum across the three assets with indicators.
        rets = sorted(v.indicators()["ret_6h"] for v in self.views.values()
                      if v.indicators() is not None)
        median_ret6h = rets[len(rets) // 2] if rets else 0.0
        if median_ret6h < BREADTH_MIN:
            return HOLD
        if ind["ret_6h"] < MOMENTUM_6H_MIN:
            return HOLD
        if ind["ret_24h"] < MOMENTUM_24H_MIN:
            return HOLD
        if ind["price"] <= ind["sma48"]:
            return HOLD
        if ind["vol"] > MAX_VOL_PER_CANDLE:
            return HOLD
        spend = (total * TRADE_SIZE_PCT) // 100
        if spend <= 0 or spend > self.cash:
            return HOLD
        view.pending = ("buy", t, spend)
        return {"action": "buy", "pct": TRADE_SIZE_PCT}

    _last_t = -1


def main():
    """Answer every line on stdin with one decision line on stdout, flushed at once,
    until end of input. An empty line is answered with a hold, like the baseline."""
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
