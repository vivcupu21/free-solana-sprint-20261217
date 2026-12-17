# Free Solana Sprint — hourly momentum bot

[![make.fun](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/vivcupu21/free-solana-sprint-20261217/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/vivcupu21/free-solana-sprint-20261217/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme)

A deterministic hourly Solana trading bot for the make.fun
[bounty](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme),
speaking the `agent-fun/bars-replay/v1` protocol (hello, then one batch
per bar, orders in reply). Python 3.13, standard library only; the
vendored `vendor/makefun_bars.py` shim from the competition kit owns
the wire format.

## Strategy

- **Ranking:** every symbol is scored on a blend of 3/6/12/24-hour log
  momentum plus a fast/slow EMA gap, penalised for sitting far below
  its recent high. Only the strongest few names are held.
- **Sizing:** inverse-volatility weights with a mild trend tilt, each
  name capped at 22.5% of equity (below the 25% harness cap), targets
  rounded to 2.5% steps so score noise does not become fee-paying
  micro-rebalances.
- **Regime gate:** total exposure follows market breadth — mostly
  invested when most symbols trend up, lightly invested in the
  least-bad names when breadth is negative, so a falling market hurts
  far less than buy-and-hold while a rising one is still captured.
  A low-signal gate and a volatility brake shrink size further in
  flat or jumpy tapes, and a drawdown brake cuts exposure well
  inside the 25% guardrail.
- **Cadence:** rebalances every 6 bars, ignoring drifts under 4% of
  equity, because orders fill at the next bar's open and each trade
  pays 10 bps fee plus 5 bps slippage. A stop-loss exits a name
  worth under 94% of cost whose trend has also turned down.
- **Guardrail:** if fills are still below the 8-trade minimum late
  in the window, a small trim (bought back next rebalance if still
  a target) tops the count up cheaply.
- **Cold start:** the first trade waits for 6 hourly bars unless a
  warm-up supplied them, and exposure ramps up over the first day
  of history.

No clock, no randomness, no network: two runs on the same bars
produce byte-identical orders.

## Layout

- `main.py` — the strategy (entrypoint).
- `vendor/makefun_bars.py` — the kit's Python protocol shim.
- `LICENSE` — MIT.
