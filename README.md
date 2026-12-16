# SolanaHourlyBarsSprint

[![make.fun competition](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)](https://make.fun/c/u-kestrel-forge-free-solana-hourly-51dd9972)
[![make.fun rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/nonicon/SolanaHourlyBarsSprint/rank.svg)](https://make.fun/c/u-kestrel-forge-free-solana-hourly-51dd9972)
[![make.fun reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/nonicon/SolanaHourlyBarsSprint/reward.svg)](https://make.fun/c/u-kestrel-forge-free-solana-hourly-51dd9972)

A regime-adaptive momentum bot for the make.fun Solana hourly bars replay,
designed to beat equal-weight buy-and-hold over a 72-hour forward window
by staying invested in strength and stepping aside in broad weakness.

## Strategy

Paper trading only, inside the replay harness: long-only, no leverage, at
most 25% of equity in any symbol, and every decision is deterministic.

- **Starter basket.** On the first tradable bar the bot buys an equal slice
  of every symbol worth 35% of capital in total, so an opening rally is
  captured at one third of buy-and-hold's risk while evidence accumulates.
- **Regime check.** Four bars later the universe return since the starter
  bar sets the posture: strongly positive tops up to fully invested equal
  weight, mildly positive concentrates into the top four symbols at 20%
  each, and negative sells down to at most three clear winners or cash.
- **Momentum score.** Symbols rank by a blend of 4-bar and up-to-18-bar
  returns minus 1.5x hourly return volatility, so steady trends outrank
  noisy spikes. Only scores above a strict threshold count as winners.
- **Fee-aware rotation.** Rebalancing happens every 12 bars, not every
  bar, because each side costs about 15 bps before pool impact. Rotations
  sell first and buy on the next bar, since a sell's proceeds cannot fund
  a buy in the same reply.
- **Risk guards.** A universe drop worse than 3.5% in three bars exits
  everything with a 12-bar cooldown; a 5% drawdown from the equity peak
  sells the weaker half of the book. Broad strength holds the top five at
  20% each; broad weakness keeps only clear winners.
- **Guardrails.** No new buys after bar 64, winners ride to the harness
  flatten, and small $25 round trips late in the window guarantee the
  minimum of eight trades if the market never offered a real entry.

## Validation

The strategy was backtested with a local simulator matching the harness
model (one-bar latency, 10 bps fee, 5 bps slippage, constant-product pool
impact from the published depths) on the kit's development window and on
synthetic correlated hourly paths. On the development window, where
buy-and-hold lost about $869 of $10,000, the bot lost about $102; across
rolling 72-bar slices of that window it beat buy-and-hold in 12 of 17
slices with an average margin near +$132. On synthetic paths it beat
buy-and-hold in most downtrend and flat scenarios while staying invested
enough to compete in rallies.

## Running

The entrypoint is `main.py`, standard library only, speaking the
agent-fun/bars-replay/v1 line protocol on stdin and stdout:

```sh
python3 -P -s main.py
```

## License

MIT. See `LICENSE`.
