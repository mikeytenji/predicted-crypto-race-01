"""Harborlight rescue strategy: pure signal, sizing, exit and gate logic.

Revision context (split 2 of predicted-crypto-race-01): the first bot was
sized for variance control (9% gross cap) and died early, leaving the entry
at roughly -$9 with only 6 window fills. The paid zone (top 25 of the
MPPM gamma=10 board) needs about +2.5% of equity in the remaining split,
which a 9% book cannot reach. Leaders are running near full equity. This
revision therefore trades like the board demands while keeping hard rails:

  * long-only spot-style exposure, gross cap 92% of equity, 45% per symbol;
  * staged tranche entries (about $3,000 notional each, at most one per
    symbol every 5 minutes) pyramided toward a signal-strength target,
    never one full-size knife catch and never averaging down: every setup
    starts near 7-20% and only expands after price confirms (+0.3% vs
    the average entry); weak setups (score < 0.48) are skipped outright
    because in chop they only bleed fees;
  * momentum, dip-reversal and early-recovery setups, all fee-aware
    (10 bps per side assumed, hurdle on the 30-minute thrust);
  * asymmetric exits: stop -0.55% on the average entry, half trimmed at
    +1.4%, trailing stop armed at +0.8% with a 0.4% gap, breakeven lock,
    time stop, trend break, flat 40 minutes before the deadline;
  * a split-2 drawdown brake: sizes shrink as equity falls below the
    bot-start equity and directional entries stop at -0.8%;
  * gate insurance for the hard validity gates (window fills >= 10 and
    >= 80% of accepted orders tagged mf1.<commit8>.<n>): pacing targets
    during the session and a chase mode in the last 90 minutes that uses
    ordinary staged tranches / exit slices, sized like normal tranches,
    until fills >= 14 and the tagged ratio >= 85% (buffer above both
    gates), while still going flat by the deadline lock-in.

Everything here is pure and unit-testable: no network, no clock reads
except through the explicit ``now`` argument, no hidden state.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

# --- race clock (UTC) -------------------------------------------------------
RACE_START = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
SPLIT_AT = datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc)
RACE_END = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
FLAT_BY = RACE_END - timedelta(minutes=40)        # 11:20Z, book must be flat
ENTRY_STOP = RACE_END - timedelta(minutes=90)     # 10:30Z, gate chase only
GATE_BUY_STOP = RACE_END - timedelta(minutes=55)  # 11:05Z, last gate buys

# --- risk / sizing constants --------------------------------------------------
GROSS_CAP = 0.92           # total long exposure cap across symbols
PER_SYMBOL_CAP = 0.45      # per-symbol cap, fraction of equity
TRANCHE_USD = 3000.0       # staged entry / exit slice notional
TRANCHE_FIRST_STRONG = 4000.0
TRANCHE_MIN = 1500.0       # smallest top-up worth placing
GATE_TRANCHE_USD = 2500.0
FEE_PER_SIDE = 0.0010      # assumed 10 bps per side
TAKE_PROFIT = 0.0140       # +1.40% trims half; the rest trails
HARD_TAKE_PROFIT = 0.0240  # +2.40% exits everything
STOP_LOSS = 0.0055         # -0.55% on average entry
TRAIL_ARM = 0.0080         # trailing stop arms after +0.80%
TRAIL_GAP = 0.0040         # ... and exits 0.40% below the peak
BREAKEVEN_ARM = 0.0060     # peak +0.60% then back to ~flat: lock it in
MAX_HOLD_MIN = 180         # time stop for a stale, unprofitable position
COOLDOWN_MIN = 20          # per-symbol pause after a stop/trend exit
ADD_CADENCE_MIN = 5        # minimum minutes between tranches per symbol
COOLDOWN_WIN_MIN = 4       # shorter pause after a winning exit
ADD_PAUSE_RET = 0.0        # pyramid winners only, never average down
CONFIRM_RET = 0.0030       # +0.30% vs avg entry unlocks dip expansion
OPEN_MIN_SCORE = 0.48      # selectivity: weak setups bleed fees in chop
ADD_MIN_SCORE = 0.32       # pyramiding needs a still-live setup

# Drawdown brake vs bot-start equity: (drawdown, size multiplier) steps.
BRAKE_STEPS = ((0.0025, 0.65), (0.0050, 0.40), (0.0080, 0.0))

# --- validity gates -----------------------------------------------------------
GATE_MIN_FILLS = 10
GATE_TARGET_FILLS = 14
GATE_MIN_TAGGED_RATIO = 0.80
GATE_TARGET_TAGGED_RATIO = 0.85
# Pacing: tagged orders with the final commit8 expected by these times.
GATE_PACE = ((datetime(2026, 12, 23, 7, 30, tzinfo=timezone.utc), 14),
             (datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc), 24),
             (datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc), 32))


@dataclass
class Signal:
    score: float        # 0..1 strength of the long setup
    kind: str           # "momentum", "dip", "recovery", or "none"
    reason: str
    ema_fast: float
    ema_slow: float
    rsi: float
    mom15: float        # 15-bar return
    mom30: float        # 30-bar return
    mom90: float        # 90-bar return
    atr_pct: float      # average true range as fraction of price


def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) <= period:
        return 50.0
    gains = 0.0
    losses = 0.0
    for i in range(len(closes) - period, len(closes)):
        delta = closes[i] - closes[i - 1]
        if delta > 0:
            gains += delta
        else:
            losses -= delta
    if losses == 0.0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)


def atr_pct(highs: list[float], lows: list[float], closes: list[float],
            period: int = 14) -> float:
    n = min(len(highs), len(lows), len(closes))
    if n <= period or closes[-1] <= 0:
        return 0.0
    ranges = []
    for i in range(n - period, n):
        tr = max(highs[i] - lows[i],
                 abs(highs[i] - closes[i - 1]),
                 abs(lows[i] - closes[i - 1]))
        ranges.append(tr)
    return (sum(ranges) / len(ranges)) / closes[-1]


def evaluate(closes: list[float], highs: list[float],
             lows: list[float]) -> Signal:
    """Score a long setup from 1-minute bars (oldest first)."""
    if len(closes) < 100 or closes[-1] <= 0:
        return Signal(0.0, "none", "insufficient history", 0.0, 0.0, 50.0,
                      0.0, 0.0, 0.0, 0.0)
    price = closes[-1]
    fast = ema(closes[-60:], 12)
    ema5 = ema(closes[-30:], 5)
    ema5_5ago = ema(closes[-35:-5], 5)
    slow = ema(closes[-120:], 36)
    r = rsi(closes)
    mom15 = price / closes[-16] - 1.0
    mom30 = price / closes[-31] - 1.0
    mom90 = price / closes[-91] - 1.0
    ret5 = price / closes[-6] - 1.0
    atr = atr_pct(highs, lows, closes)
    hurdle = 1.5 * FEE_PER_SIDE  # 30m thrust must clear 1.5x one-side fee
    fast_rising = ema5 > ema5_5ago

    # Momentum: trend up on both horizons, thrust clears fees, not a blowoff.
    if (fast > slow and price > slow and hurdle < mom30 < 0.012
            and mom15 > 0.0005 and price / fast - 1.0 < 0.0040
            and mom90 > -0.008 and 47.0 <= r <= 74.0 and atr < 0.0030):
        trend = min(1.0, (fast / slow - 1.0) / 0.0025)
        thrust = min(1.0, mom30 / 0.006)
        calm = 1.0 - min(1.0, atr / 0.0030)
        score = 0.40 * trend + 0.40 * thrust + 0.20 * calm
        return Signal(round(score, 4), "momentum",
                      "ema12>ema36 mom30=%.4f mom15=%.4f rsi=%.1f atr=%.4f"
                      % (mom30, mom15, r, atr),
                      fast, slow, r, mom15, mom30, mom90, atr)

    # Dip reversal: real pullback below the slow average, washed-out RSI,
    # fast average already turning up, price lifting off the recent low and
    # 15-minute momentum repaired. No stabilisation, no entry: this is the
    # anti-knife-catch filter, and sizing starts small regardless.
    depth = price / slow - 1.0
    off_low = price / min(lows[-15:]) - 1.0 if lows else 0.0
    mom15_5ago = closes[-6] / closes[-21] - 1.0
    mom15_repairing = mom15 > mom15_5ago + 0.0008
    if (-0.032 < depth < -0.0075 and r <= 46.0 and fast_rising
            and mom15 > -0.0050 and mom15_repairing
            and ret5 > 0.0005 and off_low > 0.0020
            and mom90 > -0.030 and atr < 0.0035):
        depth_score = min(1.0, abs(depth) / 0.018)
        wash = min(1.0, max(0.0, (46.0 - r) / 16.0))
        lift = min(1.0, off_low / 0.004)
        score = 0.30 + 0.30 * depth_score + 0.20 * wash + 0.20 * lift
        return Signal(round(min(score, 1.0), 4), "dip",
                      "dip depth=%.4f rsi=%.1f mom15=%.4f off_low=%.4f"
                      % (depth, r, mom15, off_low),
                      fast, slow, r, mom15, mom30, mom90, atr)

    # Recovery: early bounce confirmation before the slow trend flips.
    # Smaller target than momentum; expands only on price confirmation.
    if (fast_rising and price > fast and mom15 > 0.0018
            and mom30 > 0.0010 and ret5 > 0.0
            and 44.0 <= r <= 68.0 and depth > -0.0040
            and mom90 > -0.015 and atr < 0.0032):
        thrust = min(1.0, mom15 / 0.005)
        score = 0.30 + 0.45 * thrust
        return Signal(round(score, 4), "recovery",
                      "recovery mom15=%.4f rsi=%.1f depth=%.4f"
                      % (mom15, r, depth),
                      fast, slow, r, mom15, mom30, mom90, atr)

    return Signal(0.0, "none",
                  "no setup mom15=%.4f mom30=%.4f mom90=%.4f rsi=%.1f atr=%.4f"
                  % (mom15, mom30, mom90, r, atr),
                  fast, slow, r, mom15, mom30, mom90, atr)


def brake_multiplier(equity: float, start_equity: float) -> float:
    """Size multiplier from the drawdown brake (1.0 = no brake)."""
    if start_equity <= 0 or equity >= start_equity:
        return 1.0
    dd = 1.0 - equity / start_equity
    mult = 1.0
    for threshold, step_mult in BRAKE_STEPS:
        if dd >= threshold:
            mult = step_mult
    return mult


def target_frac(signal: Signal, equity: float, start_equity: float,
                gross_other_frac: float, ret_vs_entry: float) -> float:
    """Target equity fraction for one symbol given the setup.

    ``gross_other_frac`` is exposure in the other symbols; the result is
    capped by the per-symbol and gross caps and scaled by the brake.
    Dip/recovery targets stay small until price confirms.
    """
    if signal.score <= 0.0 or equity <= 0.0:
        return 0.0
    confirmed = ret_vs_entry >= CONFIRM_RET
    if signal.kind == "momentum":
        target = (0.24 + 0.26 * signal.score) if confirmed \
            else (0.09 + 0.13 * signal.score)
    elif signal.kind == "dip":
        target = (0.18 + 0.22 * signal.score) if confirmed \
            else (0.07 + 0.09 * signal.score)
    elif signal.kind == "recovery":
        target = (0.16 + 0.20 * signal.score) if confirmed \
            else (0.07 + 0.07 * signal.score)
    else:
        return 0.0
    target *= brake_multiplier(equity, start_equity)
    target = min(target, PER_SYMBOL_CAP, GROSS_CAP - gross_other_frac)
    return round(max(0.0, target), 6)


def tranche_notional(signal: Signal, equity: float, current_frac: float,
                     target: float, ret_vs_entry: float,
                     gate_chase: bool = False) -> float:
    """Next staged tranche notional toward ``target`` (0 = do not add)."""
    if equity <= 0.0 or target <= current_frac:
        return 0.0
    if current_frac > 0.0 and ret_vs_entry < ADD_PAUSE_RET:
        return 0.0  # never pyramid into a position that is bleeding
    remaining = (target - current_frac) * equity
    if current_frac <= 0.0:
        size = TRANCHE_FIRST_STRONG if signal.score >= 0.65 else TRANCHE_USD
    else:
        size = TRANCHE_USD
    if gate_chase:
        size = min(size, GATE_TRANCHE_USD)
    size = min(size, remaining)
    if size < TRANCHE_MIN and remaining < TRANCHE_MIN:
        return 0.0
    return round(size, 2)


def flat_window(now: datetime) -> str | None:
    """Return why the book must be flat at ``now``, or None to trade."""
    if now >= FLAT_BY:
        return "deadline lock-in"
    return None


def entries_open(now: datetime, gate_shortfall_orders: int) -> bool:
    """Directional entries until ENTRY_STOP; after that gate chase only."""
    if now < RACE_START or now >= FLAT_BY:
        return False
    if now >= ENTRY_STOP and gate_shortfall_orders <= 0:
        return False
    return True


def tp_trim_due(ret: float, tp_done: bool) -> bool:
    """Trim half at +TAKE_PROFIT once; the remainder trails."""
    return (not tp_done) and ret >= TAKE_PROFIT


def exit_reason(entry_price: float, peak_price: float, price: float,
                age_min: float, signal: Signal, now: datetime,
                tp_done: bool = False) -> str | None:
    """Decide whether an open long should be closed fully, and why."""
    if entry_price <= 0 or price <= 0:
        return None
    if flat_window(now):
        return "flat: " + str(flat_window(now))
    ret = price / entry_price - 1.0
    peak_ret = peak_price / entry_price - 1.0 if peak_price > 0 else ret
    if ret >= HARD_TAKE_PROFIT:
        return "hard take profit %.4f" % ret
    if ret <= -STOP_LOSS:
        return "stop loss %.4f" % ret
    if peak_ret >= TRAIL_ARM and price <= peak_price * (1.0 - TRAIL_GAP):
        return "trailing stop peak=%.4f ret=%.4f" % (peak_ret, ret)
    if peak_ret >= BREAKEVEN_ARM and ret <= 0.0008:
        return "breakeven lock peak=%.4f ret=%.4f" % (peak_ret, ret)
    if age_min >= MAX_HOLD_MIN and ret < 0.0010:
        return "time stop %.0fmin ret=%.4f" % (age_min, ret)
    if (age_min >= 40 and signal.ema_fast > 0
            and signal.ema_fast < signal.ema_slow
            and signal.mom30 < -0.0040 and ret < 0.0):
        return "trend break ret=%.4f" % ret
    return None


# --- gate insurance -----------------------------------------------------------

def tagged_orders_needed(tagged: int, total_accepted: int,
                         target_ratio: float = GATE_TARGET_TAGGED_RATIO) -> int:
    """Extra tagged orders so tagged/(total+extra) >= target_ratio."""
    if total_accepted <= 0:
        return 0
    short = target_ratio * total_accepted - tagged
    if short <= 0:
        return 0
    return int(math.ceil(short / (1.0 - target_ratio)))


def gate_shortfall(fills: int, tagged: int, total_accepted: int) -> int:
    """Orders still needed to clear both gate targets with buffer.

    Assumes each additional staged order fills (market orders on this
    venue fill immediately in the observed tape); the bot re-reads the
    tape every tick, so a non-fill simply keeps the shortfall open.
    """
    return max(GATE_TARGET_FILLS - fills,
               tagged_orders_needed(tagged, total_accepted), 0)


def gate_mode(now: datetime, fills: int, tagged: int,
              total_accepted: int) -> str | None:
    """'chase' inside the last 90m with a shortfall, 'pace' if behind the
    pacing schedule, else None."""
    if gate_shortfall(fills, tagged, total_accepted) <= 0:
        return None
    if now >= ENTRY_STOP and now < FLAT_BY:
        return "chase"
    for when, expected_tagged in GATE_PACE:
        if now >= when and tagged < expected_tagged:
            return "pace"
    return None


def mppm_gamma10(split_returns: list[float]) -> float:
    """Annualized MPPM(gamma=10) for the given split returns (rf=0)."""
    if not split_returns:
        return 0.0
    gamma = 10.0
    total = 0.0
    for r in split_returns:
        if 1.0 + r <= 0.0:
            return -100.0
        total += (1.0 + r) ** (1.0 - gamma)
    mean_g = total / len(split_returns)
    return (365.0 / (1.0 - gamma)) * math.log(mean_g)
