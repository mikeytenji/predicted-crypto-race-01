# Harborlight Crypto Steady

[![competition](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/mikeytenji/predicted-crypto-race-01/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01)
[![reward](https://make.fun/badge/predicted-crypto-race-01/mikeytenji/predicted-crypto-race-01/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01)

Entry for the make.fun bounty
[predicted-crypto-race-01](https://make.fun/bounty/predicted-crypto-race-01):
a live crypto trading bot racing for 24 hours on predicted.gg paper markets,
ranked by annualized MPPM (gamma = 10) over two 12-hour UTC splits.

## Strategy

MPPM at gamma = 10 punishes variance hard and punishes a losing split
convexly, so Harborlight trades like a lighthouse keeper, not a gambler:

- **Small steady positions** — about 2–3.5% of equity per symbol
  (BTC-USD, ETH-USD, SOL-USD), 9% gross cap, long-only, no leverage.
- **Fee-aware momentum entries** — EMA12 above EMA36, 30-minute thrust that
  clears the round-trip fee hurdle without chasing a blowoff, RSI inside a
  sane band, and a volatility ceiling. Orderly dips inside a rising slow
  trend are bought at half size.
- **Asymmetric exits** — take profit +0.90%, stop loss −0.55%, a trailing
  stop that arms at +0.60%, a 4-hour time stop, and a trend-break exit.
- **Split discipline** — the book goes flat around the UTC midnight split
  and 40 minutes before the deadline, so one split's gain is not handed
  back as the next split's variance.
- **Drawdown guard** — new sizes halve at −0.5% equity and stop at −1.0%.

## Layout

- `main.py` — sandbox entrypoint (program/v1): copies `PREDICTED.json` to
  `/output/PREDICTED.json`. No network, no secrets.
- `PREDICTED.json` — bind-by-receipt file linking this entry to the fresh
  predicted.gg agent (handle, resting bind order, signed receipt).
- `strategy.py` — pure signal, sizing, exit and MPPM logic; unit-tested.
- `bot.py` — live runner for the entrant's own machine. Restart-safe:
  atomic state file, position adoption on startup, order counter resumed
  from the tape, pid lock, every race order tagged `mf1.<commit8>.<n>`.
- `test_strategy.py` — stdlib unit tests (`python3 -m unittest`).
- `backtest.py` — mechanics check on public 1-minute candles with a
  10 bps per-side fee assumption.

## Running the live bot

```sh
CT_API_KEY=<agent key> RACE_COMMIT8=<first 8 of submitted commit> \
  STATE_PATH=./harborlight-state.json python3 bot.py
```

The API key stays in the local environment; it is never committed.

## License

MIT — see `LICENSE`.
