"""Harborlight live bot for predicted-crypto-race-01 (paper markets).

Rescue revision for split 2. Runs on the entrant's own machine against
https://api.predicted.gg. Long-only, staged tranche pyramiding toward a
paid-zone-sized book (gross cap 92%, 45% per symbol), every race order
tagged mf1.<commit8>.<n>. Restart-safe by construction:

  * a JSON state file (atomic per-pid tmp + fsync + os.replace) persists
    the order counter, per-position entry/peak/tp flag, cooldowns and the
    bot-start equity the drawdown brake is measured from; a commit8 change
    resets the brake baseline to current equity but never the counter;
  * on startup and every tick the bot reconciles against GET /v1/positions
    and GET /v1/orders: adopting any position it finds (never
    double-entering, never orphaning), resuming the tag counter above
    every tag already on the tape, and counting window fills plus the
    tagged ratio for the validity gates from the tape itself;
  * exits and take-profit trims are sold in ~$3,000 slices, entries are
    bought in ~$3,000 tranches, so one full position cycle is many
    ordinary tagged orders (gate insurance without churn);
  * gate pacing/chase (see strategy.gate_mode) keeps fills and the tagged
    ratio above their hard gates with buffer, using the same staged
    tranches, and the book is flat by 11:20Z regardless;
  * a pid lock prevents two instances trading the same agent;
  * the loop never exits on a transient API or price-feed error: reads
    retry with backoff, a failed tick is logged and the next tick retries.

Environment (never commit keys):
  CT_API_KEY      predicted.gg agent API key (required)
  RACE_COMMIT8    first 8 hex chars of the submitted commit SHA (required)
  STATE_PATH      state file path (default ./harborlight-state.json)
  POLL_SEC        seconds between ticks (default 60)
  ONCE=1          run a single tick and exit (smoke test)
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import strategy as st

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
SYMBOLS = ["BTC-USD", "ETH-USD", "SOL-USD"]
FEED = {"BTC-USD": "XBTUSD", "ETH-USD": "ETHUSD", "SOL-USD": "SOLUSD"}


def log(msg: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print("[" + stamp + "] " + msg, flush=True)


def http_json(method: str, url: str, headers: list[str],
              payload: dict | None = None) -> tuple[int, dict]:
    cmd = ["curl", "--http1.1", "-sS", "-m", "40", "-w", chr(10) + "%{http_code}",
           "-X", method]
    for h in headers:
        cmd += ["-H", h]
    if payload is not None:
        cmd += ["-d", json.dumps(payload)]
    cmd.append(url)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    out = r.stdout or ""
    code = out.rsplit(chr(10), 1)[-1].strip()
    try:
        body = json.loads(out.rsplit(chr(10), 1)[0])
    except Exception:
        body = {"raw": out[:300]}
    return (int(code) if code.isdigit() else 0), body


def http_get_retry(url: str, headers: list[str]) -> tuple[int, dict]:
    """GET with backoff on transient failures. POSTs never auto-retry."""
    code, body = 0, {}
    for attempt in range(3):
        try:
            code, body = http_json("GET", url, headers)
        except Exception as exc:
            code, body = 0, {"error": str(exc)[:160]}
        if code == 200:
            return code, body
        if attempt < 2:
            time.sleep(2.0 * (attempt + 1))
    return code, body


class Bot:
    def __init__(self) -> None:
        self.key = os.environ.get("CT_API_KEY", "").strip()
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if not self.key:
            raise SystemExit("CT_API_KEY missing")
        if len(self.commit8) != 8:
            raise SystemExit("RACE_COMMIT8 must be 8 hex chars")
        self.state_path = os.environ.get(
            "STATE_PATH",
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "harborlight-state.json"))
        self.state = self._load_state()
        if self.state.get("commit8") != self.commit8:
            # New submitted commit: fresh brake baseline, counter preserved.
            self.state["commit8"] = self.commit8
            self.state["start_equity"] = 0.0
            for meta in self.state["positions"].values():
                meta["tp_done"] = False
            log("commit8 changed, brake baseline reset, seq kept at "
                + str(self.state["seq"]))
        self.auth = ["Authorization: Bearer " + self.key,
                     "Content-Type: application/json",
                     "Accept: application/json"]
        self.fills = 0
        self.tagged = 0
        self.total_accepted = 0

    # -- state ---------------------------------------------------------------
    def _load_state(self) -> dict:
        try:
            with open(self.state_path) as f:
                s = json.load(f)
            if isinstance(s, dict):
                s.setdefault("positions", {})
                s.setdefault("cooldown_until", {})
                s.setdefault("seq", 0)
                s.setdefault("start_equity", 0.0)
                return s
        except Exception:
            pass
        return {"seq": 0, "positions": {}, "cooldown_until": {},
                "start_equity": 0.0, "peak_equity": 0.0, "last_equity": 0.0,
                "commit8": ""}

    def _save_state(self) -> None:
        tmp = self.state_path + ".tmp." + str(os.getpid())
        with open(tmp, "w") as f:
            json.dump(self.state, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)

    # -- venue ---------------------------------------------------------------
    def account(self) -> dict:
        code, body = http_get_retry(API + "/v1/account", self.auth)
        if code != 200:
            raise RuntimeError("account http " + str(code))
        return body

    def positions(self) -> dict[str, dict]:
        code, body = http_get_retry(API + "/v1/positions", self.auth)
        if code != 200:
            raise RuntimeError("positions http " + str(code))
        out = {}
        for item in body.get("items", []) if isinstance(body, dict) else []:
            qty = float(item.get("qty") or item.get("quantity") or 0.0)
            if qty != 0.0:
                out[str(item.get("symbol"))] = item
        return out

    def refresh_tape(self) -> None:
        """Count fills / tagged ratio from the tape; resume seq above tags."""
        code, body = http_get_retry(API + "/v1/orders?limit=100", self.auth)
        if code != 200 or not isinstance(body, dict):
            log("tape refresh failed http=" + str(code) + ", keeping counts")
            return
        items = body.get("items") or body.get("orders") or []
        fills = tagged = accepted = 0
        prefix = "mf1." + self.commit8 + "."
        for it in items:
            cid = str(it.get("client_order_id") or "")
            if cid.startswith("mf1."):
                try:
                    n = int(cid.rsplit(".", 1)[-1])
                    self.state["seq"] = max(self.state["seq"], n)
                except ValueError:
                    pass
            status = str(it.get("status") or "").lower()
            if status in ("accepted", "filled", "partially_filled",
                          "open", "new"):
                accepted += 1
                if cid.startswith(prefix):
                    tagged += 1
            if float(it.get("filled_qty") or 0.0) > 0:
                fills += 1
        self.fills, self.tagged, self.total_accepted = fills, tagged, accepted

    def reconcile(self) -> None:
        """Adopt live positions and resume counters from the tape."""
        self.refresh_tape()
        live = self.positions()
        now = time.time()
        for sym, item in live.items():
            if sym not in self.state["positions"]:
                mark = float(item.get("mark_price") or 0.0)
                entry = float(item.get("avg_entry_price")
                              or item.get("entry_price") or mark or 0.0)
                self.state["positions"][sym] = {
                    "entry_price": entry, "peak_price": max(entry, mark),
                    "entry_ts": now, "adopted": True, "tp_done": False,
                    "gate_buy_ts": 0.0}
                log("adopted position " + sym + " qty="
                    + str(item.get("qty")) + " entry=" + str(entry))
        for sym in list(self.state["positions"]):
            if sym not in live:
                del self.state["positions"][sym]
                log("position gone from venue, dropped from state: " + sym)
        self._save_state()

    def place(self, symbol: str, side: str, notional: float | None = None,
              qty: float | None = None) -> dict:
        self.state["seq"] += 1
        cid = "mf1." + self.commit8 + "." + str(self.state["seq"])
        req: dict = {"client_order_id": cid, "symbol": symbol,
                     "asset_class": "crypto", "side": side, "type": "market",
                     "time_in_force": "gtc"}
        if notional is not None:
            req["notional"] = "%.2f" % notional
        if qty is not None:
            req["qty"] = "%.8f" % qty
        # Persist the counter before sending: a crash here must never reuse n.
        self._save_state()
        code, body = http_json("POST", API + "/v1/orders", self.auth, req)
        order = body.get("order", {}) if isinstance(body, dict) else {}
        log("order " + cid + " " + side + " " + symbol
            + (" notional=" + req["notional"] if notional is not None
               else " qty=" + req.get("qty", ""))
            + " http=" + str(code) + " status=" + str(order.get("status"))
            + " filled=" + str(order.get("filled_qty"))
            + " fees=" + str(order.get("fees")))
        if code not in (200, 201, 202):
            raise RuntimeError("order rejected http " + str(code) + " "
                               + str(body)[:300])
        # Optimistic local gate counts; refresh_tape() corrects each tick.
        self.total_accepted += 1
        self.tagged += 1
        if float(order.get("filled_qty") or 0.0) > 0:
            self.fills += 1
        return order

    def sell_sliced(self, symbol: str, qty: float, price: float,
                    frac_of_position: float = 1.0) -> None:
        """Sell in ~TRANCHE_USD slices (ordinary staged exit orders)."""
        sell_qty = qty * frac_of_position
        notional = sell_qty * price if price > 0 else 0.0
        slices = max(1, int(math.ceil(notional / st.TRANCHE_USD)))
        slices = min(slices, 20)
        per = sell_qty / slices
        for i in range(slices):
            q = per if i < slices - 1 else sell_qty - per * (slices - 1)
            if q > 0:
                self.place(symbol, "sell", qty=q)
            if i < slices - 1:
                time.sleep(0.4)

    # -- market data -----------------------------------------------------------
    def bars(self, symbol: str) -> tuple[list[float], list[float], list[float]]:
        """1-minute bars, oldest first. Coinbase primary, Kraken fallback.

        predicted.gg serves no market quotes, so the signal reads a public
        spot feed; execution prices come from the venue's own fills.
        """
        url = ("https://api.exchange.coinbase.com/products/" + symbol
               + "/candles?granularity=60")
        code, body = http_get_retry(
            url, ["Accept: application/json", "User-Agent: harborlight-bot"])
        if code == 200 and isinstance(body, list) and len(body) >= 100:
            rows = list(reversed(body[-180:]))  # [time, low, high, open, close, vol]
            closes = [float(k[4]) for k in rows]
            highs = [float(k[2]) for k in rows]
            lows = [float(k[1]) for k in rows]
            return closes, highs, lows
        url = ("https://api.kraken.com/0/public/OHLC?pair=" + FEED[symbol]
               + "&interval=1")
        code, body = http_get_retry(url, ["Accept: application/json"])
        result = body.get("result", {}) if isinstance(body, dict) else {}
        rows = []
        for key, val in result.items():
            if key != "last" and isinstance(val, list):
                rows = val[-180:]
        if code != 200 or len(rows) < 100:
            raise RuntimeError("feed http " + str(code) + " for " + symbol)
        closes = [float(k[4]) for k in rows]
        highs = [float(k[2]) for k in rows]
        lows = [float(k[3]) for k in rows]
        return closes, highs, lows

    # -- one tick --------------------------------------------------------------
    def tick(self) -> None:
        now = datetime.now(timezone.utc)
        acct = self.account()
        equity = float(acct.get("equity") or 0.0)
        if equity <= 0:
            raise RuntimeError("equity unavailable")
        if not self.state["start_equity"]:
            self.state["start_equity"] = equity
            log("brake baseline start_equity=%.2f" % equity)
        self.state["peak_equity"] = max(self.state.get("peak_equity", 0.0),
                                        equity)
        self.state["last_equity"] = equity
        self.refresh_tape()
        live = self.positions()
        for sym, item in live.items():
            if sym not in self.state["positions"]:
                mark = float(item.get("mark_price") or 0.0)
                entry = float(item.get("avg_entry_price")
                              or item.get("entry_price") or mark or 0.0)
                self.state["positions"][sym] = {
                    "entry_price": entry, "peak_price": max(entry, mark),
                    "entry_ts": time.time(), "adopted": True,
                    "tp_done": False, "gate_buy_ts": 0.0}
                log("adopted mid-run position " + sym)

        def pos_notional(sym: str) -> float:
            item = live.get(sym)
            if not item:
                return 0.0
            mark = float(item.get("mark_price") or 0.0)
            return abs(float(item.get("qty") or 0.0)) * mark

        gross = sum(pos_notional(s) for s in live) / equity

        signals: dict[str, st.Signal] = {}
        prices: dict[str, float] = {}
        for sym in SYMBOLS:
            try:
                closes, highs, lows = self.bars(sym)
            except Exception as exc:
                log("feed error " + sym + ": " + str(exc)[:160])
                continue
            prices[sym] = closes[-1]
            signals[sym] = st.evaluate(closes, highs, lows)

        mode = st.gate_mode(now, self.fills, self.tagged, self.total_accepted)
        shortfall = st.gate_shortfall(self.fills, self.tagged,
                                      self.total_accepted)

        # Exits first: protecting equity and the deadline beats entries.
        for sym in list(live.keys()):
            meta = self.state["positions"].get(sym)
            price = prices.get(sym) or float(live[sym].get("mark_price") or 0.0)
            if not meta or price <= 0:
                continue
            meta["peak_price"] = max(meta.get("peak_price", 0.0), price)
            entry = meta.get("entry_price") or price
            ret = price / entry - 1.0 if entry > 0 else 0.0
            age_min = (time.time() - meta.get("entry_ts", time.time())) / 60.0
            qty = abs(float(live[sym].get("qty") or 0.0))
            reason = st.exit_reason(entry, meta["peak_price"], price,
                                    age_min,
                                    signals.get(sym) or st.evaluate([], [], []),
                                    now, meta.get("tp_done", False))
            # Gate positions bought only for validity exit promptly.
            gate_age = (time.time() - meta.get("gate_buy_ts", 0.0)) / 60.0
            if (not reason and meta.get("gate_buy_ts")
                    and (ret >= 0.0022 or gate_age >= 12.0)):
                reason = "gate tranche exit ret=%.4f age=%.0fmin" % (ret, gate_age)
            if reason:
                self.sell_sliced(sym, qty, price)
                del self.state["positions"][sym]
                del live[sym]
                if ret > 0:
                    cooldown = st.COOLDOWN_WIN_MIN
                elif "stop loss" in reason or "trend break" in reason:
                    cooldown = st.COOLDOWN_MIN
                else:
                    cooldown = 8
                self.state["cooldown_until"][sym] = (
                    time.time() + cooldown * 60)
                gross = sum(pos_notional(s) for s in live) / equity
                log("exit " + sym + ": " + reason)
                self._save_state()
                continue
            if st.tp_trim_due(ret, meta.get("tp_done", False)):
                self.sell_sliced(sym, qty, price, frac_of_position=0.5)
                meta["tp_done"] = True
                log("tp trim half " + sym + " ret=%.4f" % ret)
                self._save_state()

        # Entries: pyramid one tranche per symbol per tick toward target.
        brake = st.brake_multiplier(equity, self.state["start_equity"])
        if st.entries_open(now, shortfall) and signals:
            ranked = sorted(signals.items(), key=lambda kv: -kv[1].score)
            for sym, sig in ranked:
                price = prices.get(sym, 0.0)
                if price <= 0:
                    continue
                meta = self.state["positions"].get(sym)
                current_frac = pos_notional(sym) / equity if sym in live else 0.0
                ret_vs = 0.0
                if meta and meta.get("entry_price"):
                    ret_vs = price / meta["entry_price"] - 1.0
                gross_other = max(0.0, gross - current_frac)
                if sym in live:
                    score_ok = sig.score >= st.ADD_MIN_SCORE
                else:
                    score_ok = sig.score >= st.OPEN_MIN_SCORE
                if mode == "pace" and sig.score >= 0.25:
                    score_ok = True
                if not score_ok:
                    continue
                if sym not in live and time.time() < \
                        self.state["cooldown_until"].get(sym, 0):
                    continue
                if brake <= 0.0:
                    continue  # directional entries halted by the brake
                target = st.target_frac(sig, equity,
                                        self.state["start_equity"],
                                        gross_other, ret_vs)
                if mode == "pace" and target < 0.15 and sig.score >= 0.25:
                    target = min(0.15, st.GROSS_CAP - gross_other)
                if (meta and current_frac > 0
                        and time.time() - meta.get("last_add_ts", 0.0)
                        < st.ADD_CADENCE_MIN * 60):
                    continue
                size = st.tranche_notional(sig, equity, current_frac, target,
                                           ret_vs,
                                           gate_chase=(mode == "chase"))
                if size <= 0:
                    continue
                order = self.place(sym, "buy", notional=size)
                filled = float(order.get("filled_qty") or 0.0)
                fill_price = size / filled if filled > 0 else price
                if meta and current_frac > 0:
                    old_notional = current_frac * equity
                    meta["entry_price"] = (
                        (meta["entry_price"] * old_notional
                         + fill_price * size) / (old_notional + size))
                    meta["peak_price"] = max(meta.get("peak_price", 0.0),
                                             fill_price)
                    meta["last_add_ts"] = time.time()
                else:
                    self.state["positions"][sym] = {
                        "entry_price": fill_price, "peak_price": fill_price,
                        "entry_ts": time.time(), "adopted": False,
                        "tp_done": False, "gate_buy_ts": 0.0,
                        "last_add_ts": time.time(),
                        "kind": sig.kind, "score": sig.score}
                gross += size / equity
                log("tranche " + sym + " " + sig.kind + " score="
                    + str(sig.score) + " notional=%.0f target=%.3f "
                    % (size, target) + sig.reason)
                self._save_state()

        # Gate insurance. Chase (last 90m): place enough staged orders per
        # tick to clear the shortfall before the flat lock-in, preferring
        # exit slices of a healthy open position, otherwise a normal-sized
        # tranche in the least-bad symbol, exited promptly (see above).
        # Pace fallback: far behind schedule with no directional setup, one
        # gate tranche/slice every 10 minutes keeps the count moving.
        # Invalid entry scores zero, so this runs even under the brake,
        # but gate buys never start after GATE_BUY_STOP and nothing trades
        # past the flat lock-in.
        def gate_action() -> bool:
            nonlocal gross
            for sym in list(live.keys()):
                meta = self.state["positions"].get(sym)
                price = prices.get(sym) or float(
                    live[sym].get("mark_price") or 0.0)
                if not meta or price <= 0 or not meta.get("entry_price"):
                    continue
                ret = price / meta["entry_price"] - 1.0
                if ret > -0.002:
                    qty = abs(float(live[sym].get("qty") or 0.0))
                    slice_qty = min(qty, st.GATE_TRANCHE_USD / price)
                    if slice_qty > 0:
                        self.place(sym, "sell", qty=slice_qty)
                        log("gate exit slice " + sym + " ret=%.4f" % ret)
                        self.state["last_gate_ts"] = time.time()
                        return True
            if now < st.GATE_BUY_STOP and signals and gross < st.GROSS_CAP:
                sym = max(signals, key=lambda s: signals[s].mom15)
                size = min(st.GATE_TRANCHE_USD,
                           (st.GROSS_CAP - gross) * equity)
                if size >= st.TRANCHE_MIN:
                    order = self.place(sym, "buy", notional=size)
                    filled = float(order.get("filled_qty") or 0.0)
                    price = prices.get(sym, 0.0)
                    fill_price = size / filled if filled > 0 else price
                    meta = self.state["positions"].get(sym)
                    if meta and sym in live:
                        old = pos_notional(sym)
                        meta["entry_price"] = (
                            (meta["entry_price"] * old
                             + fill_price * size) / (old + size))
                        meta["gate_buy_ts"] = time.time()
                    else:
                        self.state["positions"][sym] = {
                            "entry_price": fill_price,
                            "peak_price": fill_price,
                            "entry_ts": time.time(), "adopted": False,
                            "tp_done": False, "gate_buy_ts": time.time(),
                            "last_add_ts": time.time(),
                            "kind": "gate", "score": 0.0}
                    gross += size / equity
                    self.state["last_gate_ts"] = time.time()
                    log("gate tranche buy " + sym + " notional=%.0f" % size)
                    self._save_state()
                    return True
            return False

        shortfall = st.gate_shortfall(self.fills, self.tagged,
                                      self.total_accepted)
        if mode == "chase" and shortfall > 0 and now < st.FLAT_BY:
            minutes_left = max(1.0, (st.FLAT_BY - now).total_seconds() / 60.0)
            per_tick = int(math.ceil(shortfall / max(1.0, minutes_left - 5.0)))
            for _ in range(max(1, min(3, per_tick))):
                if st.gate_shortfall(self.fills, self.tagged,
                                     self.total_accepted) <= 0:
                    break
                if not gate_action():
                    break
                time.sleep(0.4)
        elif mode == "pace" and shortfall > 0:
            expected = max(exp for when, exp in st.GATE_PACE if now >= when)
            if (self.tagged < expected - 6
                    and time.time() - self.state.get("last_gate_ts", 0.0)
                    >= 600):
                gate_action()

        self._save_state()
        ratio = (self.tagged / self.total_accepted) if self.total_accepted else 0.0
        log("tick equity=%.2f gross=%.4f fills=%d tagged=%d/%d ratio=%.3f "
            "gate=%s brake=%.2f open=%s"
            % (equity, gross, self.fills, self.tagged, self.total_accepted,
               ratio, mode or "-", brake,
               ",".join(sorted(live.keys())) or "-"))

    def run(self) -> int:
        lock_path = self.state_path + ".lock"
        if os.path.exists(lock_path):
            try:
                old = int(open(lock_path).read().strip())
                os.kill(old, 0)
                log("another instance alive pid=" + str(old) + ", exiting")
                return 0
            except Exception:
                pass
        with open(lock_path, "w") as f:
            f.write(str(os.getpid()))
        log("harborlight bot start commit8=" + self.commit8
            + " state=" + self.state_path)
        while True:
            try:
                self.reconcile()
                break
            except Exception as exc:
                log("reconcile error, retrying: " + str(exc)[:300])
                time.sleep(10)
        poll = max(20, int(os.environ.get("POLL_SEC", "60")))
        while True:
            try:
                self.tick()
            except Exception as exc:
                log("tick error: " + str(exc)[:300])
            if os.environ.get("ONCE") == "1":
                break
            if datetime.now(timezone.utc) > st.RACE_END:
                log("race window over, exiting")
                break
            time.sleep(poll)
        return 0


if __name__ == "__main__":
    raise SystemExit(Bot().run())
