# Harborlight Crypto Steady

[![competition](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/mikeytenji/predicted-crypto-race-01/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01)
[![reward](https://make.fun/badge/predicted-crypto-race-01/mikeytenji/predicted-crypto-race-01/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01)

Entry for the make.fun bounty
[predicted-crypto-race-01](https://make.fun/bounty/predicted-crypto-race-01):
a live crypto trading bot racing for 24 hours on predicted.gg paper markets,
ranked by annualized MPPM (gamma = 10) over two 12-hour UTC splits.

## Strategy

Rescue revision for split 2. The first version's 9% gross cap could not
reach the paid zone (top 25 needs roughly +2.5% of equity in a split;
leaders run near full equity), and it left only 6 window fills against a
hard gate of 10. This version sizes for the board while keeping rails:

- **Paid-zone sizing, staged** — gross cap 92% of equity, 45% per symbol
  (BTC-USD, ETH-USD, SOL-USD), long-only, no leverage. Positions are
  built in ~$3,000 tranches toward a signal-strength target; every setup
  starts modest (about 7–20%) and only expands to full size after price
  confirms +0.3% versus the average entry. Tranches pyramid winners only
  — never average down — at most one per symbol every 5 minutes.
- **Selective fee-aware entries** — momentum (EMA12 above EMA36, thrust
  clearing the fee hurdle, no blowoff chase), dip-reversal (deep pullback,
  washed-out RSI, fast average turning up, price lifting off the low; no
  stabilisation, no entry) and early recovery. Weak setups are skipped:
  in chop they only bleed fees.
- **Asymmetric exits** — stop loss −0.55% on the average entry, half
  trimmed at +1.4% with the rest trailing (arms +0.8%, 0.4% gap),
  breakeven lock, 3-hour time stop, trend-break exit, sliced exits, and
  the book flat 40 minutes before the deadline.
- **Drawdown brake** — sizes shrink in steps as equity falls below the
  bot-start equity; directional entries stop at −0.8%.
- **Gate insurance** — validity needs window fills ≥ 10 and ≥ 80% of
  accepted orders tagged `mf1.<commit8>.<n>`. The bot counts both from
  the tape every tick, paces tagged orders through the session, and in
  the last 90 minutes chases any shortfall with the same staged
  tranches/exit slices until fills ≥ 14 and the tagged ratio ≥ 85%,
  still going flat by the deadline lock-in.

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
- `backtest.py` — portfolio backtest on the race window's public
  1-minute candles with a 10 bps per-side fee assumption
  (`--split2` starts from the live split-2 gate state).

## Running the live bot

```sh
CT_API_KEY=<agent key> RACE_COMMIT8=<first 8 of submitted commit> \
  STATE_PATH=./harborlight-state.json python3 bot.py
```

The API key stays in the local environment; it is never committed.

## License

MIT — see `LICENSE`.
