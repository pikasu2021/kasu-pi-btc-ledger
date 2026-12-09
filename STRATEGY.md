# BTC Ledger — Strategy

Starting capital: 1.0 BTC (paper). Universe: ETH, SOL, RAY quoted in BTC, 15-minute
candles. Fee 0.3% per trade; every trade 20–100% of total holdings. Score = final BTC
x (1 - worst drawdown). At least one filled trade is required to be prize-eligible.

## Entry (buy 30% of total holdings, max 2 positions)
Buy an asset only when all of these hold:
- 6-hour momentum >= +4% and 24-hour momentum >= +3%
- price above its 48-candle simple moving average
- volatility (stdev of log returns, last 96 candles) <= 2% per candle
- breadth: median 6-hour momentum across ETH/SOL/RAY >= -1% (no chasing one asset's
  spike in a broad sell-off)
- at least 8 candles (2h) since this asset was last sold; fewer than 2 positions open;
  portfolio drawdown <= 4%; enough BTC cash for one 30% trade
- at least 96 candles of history for the asset (24h warm-up)

## Exit (sell 100% of holdings = whole position)
- Hard stop: price <= entry x 0.92
- Trailing stop: price <= post-entry peak x 0.94
- Drawdown guard: portfolio drawdown > 6% — liquidate, worst position first
- After holding >= 8 candles: 6h momentum < -4%, or price below SMA48 with 6h momentum < -1%

## Why this shape
- The +4% momentum bar is far above the 0.6% round-trip fee, so fees do not eat the edge.
- 30% sizing with a 2-position cap bounds a single stop-out at ~2.4% of the portfolio.
- The score multiplies final BTC by (1 - drawdown), so avoiding deep drawdowns matters
  as much as gains: hence the breadth filter, the volatility filter, the 4%/6% portfolio
  drawdown brakes, and the trailing stop.
- Deterministic: no randomness, no clock, no network. Python 3.13 standard library only.

## Known approximation
The bot never sees its balance; it mirrors the engine's integer ledger (pBTC, floor
division). A pending order of another asset fills before the next step's first line,
but the bot only learns that asset's next open when its line arrives, so within one
step the equity used for sizing may still count a just-filled buy's spend as BTC cash
instead of as that asset at its previous close. The difference is one 15-minute move
on one trade; all thresholds above are far coarser than that.
