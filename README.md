# BTC Ledger — Trade 3 Assets, Keep the Most BTC

Entry for Make.fun competition
`u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4` ($50, practice
window 2026-12-01T00:15Z–2026-12-04T00:00Z, final window
2026-12-11T12:15Z–2026-12-14T12:00Z).

- `main.py` — the bot. Python 3.13 stdlib only, deterministic, no network,
  no clock. Speaks the kit's `agent-fun/btc-ledger/v1` line protocol on
  stdin/stdout: one 15-minute candle per line (ETH, SOL, RAY quoted in BTC),
  one decision per line (`hold` / `buy pct` / `sell pct`, pct 20–100).
- `STRATEGY.md` — how the bot decides (entry/exit rules, sizing, drawdown
  control, known ledger approximation).
- `LICENSE` — MIT.

## Strategy in one paragraph

Conservative multi-asset momentum: buy 30% of total holdings (max 2
positions) only when 6h momentum >= +4%, 24h momentum >= +3%, price above
its 48-candle SMA, 96-candle log-return volatility <= 2%/candle, and median
6h momentum across the three assets >= -1% (breadth filter). Sell the whole
position on a hard stop (-8% vs entry), trailing stop (-6% vs peak),
portfolio drawdown > 6%, or (after holding >= 8 candles) momentum reversal
below -4% / trend break below SMA48. Minimum hold 8 candles, 8-candle
re-entry cooldown, no new positions while drawdown > 4%.

## Grade locally

From the unpacked kit directory:

```
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker
```

The kit checks its files against `kit.json`, replays the frozen practice
dataset (`dataset/`, 288 steps) and runs the bot twice; the two runs must
agree on every line.
