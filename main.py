#!/usr/bin/env python3
"""BTC Ledger bot — conservative multi-asset momentum, fresh rewrite.

Reads one 15-minute candle per line on stdin (ETH, SOL, RAY quoted in BTC,
prices as integer pBTC strings) and answers exactly one decision per line:
{"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}.

Strategy (see STRATEGY.md): buy 30% of total holdings (max 2 positions)
only on strong 6h/24h momentum above the 48-candle SMA, with a volatility
cap and a cross-asset breadth filter. Exit on a hard stop (-8% vs entry),
a trailing stop (-6% vs post-entry peak), a portfolio drawdown guard
(>6%), or, after holding >= 8 candles, a momentum reversal / trend break.
Minimum hold 8 candles, 8-candle re-entry cooldown, no new entries while
portfolio drawdown > 4%.

Deterministic: Python 3.13 standard library only, no randomness, no clock,
no network. The bot mirrors the engine's integer pBTC ledger (floor
division) so its sizing matches the fills it will actually get.
"""

import json
import math
import sys

# --- Strategy parameters (from STRATEGY.md) -------------------------------
BUY_PCT = 30            # percent of total holdings per buy
MAX_POSITIONS = 2       # at most this many open positions
MOM6_MIN = 0.04         # 6h momentum >= +4% to buy
MOM24_MIN = 0.03        # 24h momentum >= +3% to buy
VOL_MAX = 0.02          # stdev of log returns, last 96 candles, <= 2%/candle
BREADTH_MIN = -0.01     # median 6h momentum across assets >= -1%
HARD_STOP = 0.92        # sell when price <= entry * 0.92
TRAIL_STOP = 0.94       # sell when price <= post-entry peak * 0.94
ENTRY_DD_MAX = 0.04     # no new buys while portfolio drawdown > 4%
EXIT_DD_MAX = 0.06      # liquidate when portfolio drawdown > 6%
MIN_HOLD = 8            # candles before momentum/trend exits may fire
COOLDOWN = 8            # candles after a sell before re-entering same asset
WARMUP = 97             # closes needed (96 prior candles + current)
SMA_LEN = 48            # candles in the trend average
MOM6_LEN = 24           # candles in 6 hours
MOM24_LEN = 96          # candles in 24 hours
VOL_LEN = 96            # log returns in the volatility window
FEE_NUM = 9970          # 0.3% fee: keep 9970/10000 of the gross amount
SCALE = 10 ** 12        # pBTC per BTC; also 1e-12 units per asset unit
START_BTC = 10 ** 12    # starting capital, 1.0 BTC in pBTC

ASSETS = ("ETH", "SOL", "RAY")


def momentum(closes, lag):
    """Fractional price change over `lag` candles, or None if too short."""
    if len(closes) <= lag:
        return None
    prev = closes[-1 - lag]
    if prev <= 0:
        return None
    return closes[-1] / prev - 1.0


def sma(closes, length):
    """Simple moving average of the last `length` closes."""
    if len(closes) < length:
        return None
    return sum(closes[-length:]) / length


def log_return_vol(closes, length):
    """Population stdev of log returns over the last `length` returns."""
    rets = []
    for i in range(max(1, len(closes) - length), len(closes)):
        if closes[i - 1] <= 0 or closes[i] <= 0:
            return None
        rets.append(math.log(closes[i] / closes[i - 1]))
    if len(rets) < 2:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


class Position:
    """One open position, mirrored in integer ledger units."""

    __slots__ = ("qty", "entry", "peak", "held")

    def __init__(self, qty, entry):
        self.qty = qty          # in 1e-12 units of the asset
        self.entry = entry      # fill price, pBTC per whole unit
        self.peak = entry       # highest close seen since entry
        self.held = 0           # candles held (lines seen since fill)


class Bot:
    def __init__(self):
        self.cash = START_BTC
        self.closes = {a: [] for a in ASSETS}
        self.positions = {}     # asset -> Position
        self.pending = {}       # asset -> ("buy"/"sell", spend_or_qty, step)
        self.last_sell_step = {a: -10 ** 9 for a in ASSETS}
        self.step = -1
        self.last_t = None
        self.peak_equity = START_BTC

    # -- ledger helpers ----------------------------------------------------
    def latest_close(self, asset):
        hist = self.closes[asset]
        return hist[-1] if hist else 0

    def equity(self):
        total = self.cash
        for asset, pos in self.positions.items():
            total += pos.qty * self.latest_close(asset) // SCALE
        return total

    def drawdown(self):
        eq = self.equity()
        if eq > self.peak_equity:
            self.peak_equity = eq
        if self.peak_equity <= 0:
            return 0.0
        return (self.peak_equity - eq) / self.peak_equity

    def reserved_spend(self):
        """BTC already committed to pending buys not yet filled."""
        return sum(
            spend for kind, spend, _ in self.pending.values() if kind == "buy"
        )

    # -- order fills (orders fill at the next candle's open) ---------------
    def settle_pending(self, asset, open_price, step):
        order = self.pending.pop(asset, None)
        if order is None:
            return
        kind, amount, target_step = order
        if step != target_step:
            return  # asset had no candle at the next step: order rejected
        if kind == "buy":
            spend = amount
            gross = spend * FEE_NUM // 10000
            qty = gross * SCALE // open_price if open_price > 0 else 0
            if qty <= 0:
                return  # floors to zero: rejected at the fill
            self.cash -= spend
            self.positions[asset] = Position(qty, open_price)
        else:  # sell
            pos = self.positions.get(asset)
            if pos is None:
                return
            qty = min(pos.qty, amount)
            if qty <= 0:
                return
            proceeds = (qty * open_price // SCALE) * FEE_NUM // 10000
            self.cash += proceeds
            pos.qty -= qty
            if pos.qty <= 0:
                del self.positions[asset]
                self.last_sell_step[asset] = step

    # -- per-line decision --------------------------------------------------
    def decide(self, asset, close, step):
        hist = self.closes[asset]
        pos = self.positions.get(asset)

        if pos is not None:
            pos.held += 1
            if close > pos.peak:
                pos.peak = close

        eq = self.equity()
        dd = self.drawdown()

        if pos is not None:
            # Hard stop: -8% vs entry. Trailing stop: -6% vs peak.
            if close <= pos.entry * HARD_STOP:
                return self._sell(asset, eq)
            if close <= pos.peak * TRAIL_STOP:
                return self._sell(asset, eq)
            # Drawdown guard: liquidate the worst position first, where
            # "worst" means the lowest current price relative to entry.
            if dd > EXIT_DD_MAX:
                worst = min(
                    self.positions,
                    key=lambda a: self.latest_close(a) / self.positions[a].entry,
                )
                if worst == asset:
                    return self._sell(asset, eq)
            # Momentum / trend exits, only after the minimum hold.
            if pos.held >= MIN_HOLD:
                mom6 = momentum(hist, MOM6_LEN)
                if mom6 is not None and mom6 < -MOM6_MIN:
                    return self._sell(asset, eq)
                avg48 = sma(hist, SMA_LEN)
                if (
                    avg48 is not None
                    and mom6 is not None
                    and close < avg48
                    and mom6 < -0.01
                ):
                    return self._sell(asset, eq)
            return {"action": "hold"}

        # No position: consider an entry.
        if len(self.positions) >= MAX_POSITIONS:
            return {"action": "hold"}
        if asset in self.pending:
            return {"action": "hold"}
        if step - self.last_sell_step[asset] < COOLDOWN:
            return {"action": "hold"}
        if dd > ENTRY_DD_MAX:
            return {"action": "hold"}
        if len(hist) < WARMUP:
            return {"action": "hold"}

        mom6 = momentum(hist, MOM6_LEN)
        mom24 = momentum(hist, MOM24_LEN)
        if mom6 is None or mom24 is None:
            return {"action": "hold"}
        if mom6 < MOM6_MIN or mom24 < MOM24_MIN:
            return {"action": "hold"}

        avg48 = sma(hist, SMA_LEN)
        if avg48 is None or close <= avg48:
            return {"action": "hold"}

        vol = log_return_vol(hist, VOL_LEN)
        if vol is None or vol > VOL_MAX:
            return {"action": "hold"}

        # Breadth: median 6h momentum across all three assets >= -1%.
        moms = []
        for other in ASSETS:
            m = momentum(self.closes[other], MOM6_LEN)
            if m is not None:
                moms.append(m)
        if not moms:
            return {"action": "hold"}
        moms.sort()
        median = moms[len(moms) // 2]
        if median < BREADTH_MIN:
            return {"action": "hold"}

        spend = eq * BUY_PCT // 100
        if spend <= 0 or spend > self.cash - self.reserved_spend():
            return {"action": "hold"}
        self.pending[asset] = ("buy", spend, step + 1)
        return {"action": "buy", "pct": BUY_PCT}

    def _sell(self, asset, eq):
        """Sell the whole position: ask for 100% of total holdings."""
        pos = self.positions[asset]
        amount = eq * SCALE // self.latest_close(asset)
        self.pending[asset] = ("sell", amount, self.step + 1)
        return {"action": "sell", "pct": 100}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            asset = msg["asset"]
            close = int(msg["close"])
            open_price = int(msg["open"])
            t = int(msg["t"])
        except (KeyError, TypeError, ValueError):
            out.write('{"action":"hold"}\n')
            out.flush()
            continue
        if asset not in ASSETS or close <= 0 or open_price <= 0:
            out.write('{"action":"hold"}\n')
            out.flush()
            continue

        # A new timestamp means a new 15-minute step.
        if bot.last_t is None or t != bot.last_t:
            bot.step += 1
            bot.last_t = t

        bot.settle_pending(asset, open_price, bot.step)
        bot.closes[asset].append(close)
        decision = bot.decide(asset, close, bot.step)
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
