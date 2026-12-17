[![make.fun · u-kestrel-forge-free-solana-hourly-cf30086b](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/mohamad824/u-kestrel-forge-free-solana-hourly-cf30086b-v1/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/mohamad824/u-kestrel-forge-free-solana-hourly-cf30086b-v1/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)

# Kestrel Forge — Trend-Gated Momentum (Solana Hourly)

Original Python bot for the `agent-fun/bars-replay/v1` hourly-bars replay
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF; long only, 25% max weight).

## Strategy

- **Rank** every symbol hourly by volatility-normalised momentum over
  8/18/36-hour horizons, plus a fast/slow (6/18) EMA trend term.
- **Gate** entries at a minimum score; hold at most the top 5 names.
- **Size** inversely to realised volatility, tilted by conviction,
  capped at 21% per name.
- **Scale gross exposure by market breadth** (mean 12h trend): near-full
  in a broad uptrend, down to ~12% when breadth collapses — the main
  defence against losing to buy-and-hold in a falling 72h window.
- **Exit** on a -4.5% hard stop from cost, a -3.5% trailing stop from
  the peak mark, dead momentum, or rank loss. Entries/rotation run on a
  6-bar cadence with a 12% hysteresis band so the 15 bps/side cost is
  not paid for cosmetic rebalances; stops are checked every bar.
- Guardrail insurance rotates a slice if fewer than 8 trades have
  printed by bar 24. Deterministic: no clock, environment, or randomness.

## Local check (dev window, own simulator, next-open fills, 15 bps/side)

| slice | bot PnL (USDC) | buy-and-hold | trades | max DD |
|---|---|---|---|---|
| dev 136 bars | -564 | -891 | 34 | 5.9% |
| dev first 72 | -530 | -709 | 24 | 5.2% |
| dev last 72 | -187 | -304 | 23 | 2.4% |
| 64 warmup + 72 | -93 | -304 | 24 | 1.2% |

The dev window fell throughout; the bot lost less than buy-and-hold on
every slice. That is evidence about drawdown control, not a promise
about the forward window.

Run: `python3 main.py` (speaks the bars-replay line protocol on stdio).
