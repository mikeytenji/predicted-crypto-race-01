"""Harborlight live bot for predicted-crypto-race-01 (paper markets).

Runs on the entrant's own machine against https://api.predicted.gg.
Long-only, small steady positions, every race order tagged
mf1.<commit8>.<n>. Restart-safe by construction:

  * a JSON state file (atomic tmp+fsync+replace) persists the order counter,
    per-position entry/peak, cooldowns, start equity and fill estimate;
  * on startup the bot reconciles against GET /v1/positions and
    GET /v1/orders, adopting any position it finds (never double-entering,
    never orphaning a position left by a killed process) and resuming the
    order counter above every tag already on the tape;
  * a pid lock prevents two instances trading the same agent;
  * the loop never exits on a transient API or price-feed error.

Environment (never commit keys):
  CT_API_KEY      predicted.gg agent API key (required)
  RACE_COMMIT8    first 8 hex chars of the submitted commit SHA (required)
  STATE_PATH      state file path (default ./harborlight-state.json)
  POLL_SEC        seconds between ticks (default 60)
  ONCE=1          run a single tick and exit (smoke test)
"""

from __future__ import annotations

import json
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
        self.auth = ["Authorization: Bearer " + self.key,
                     "Content-Type: application/json",
                     "Accept: application/json"]

    # -- state ---------------------------------------------------------------
    def _load_state(self) -> dict:
        try:
            with open(self.state_path) as f:
                s = json.load(f)
            if isinstance(s, dict):
                return s
        except Exception:
            pass
        return {"seq": 0, "fills_est": 0, "orders": 0, "positions": {},
                "cooldown_until": {}, "start_equity": 0.0,
                "peak_equity": 0.0, "last_equity": 0.0}

    def _save_state(self) -> None:
        tmp = self.state_path + ".tmp." + str(os.getpid())
        with open(tmp, "w") as f:
            json.dump(self.state, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)

    # -- venue ---------------------------------------------------------------
    def account(self) -> dict:
        code, body = http_json("GET", API + "/v1/account", self.auth)
        if code != 200:
            raise RuntimeError("account http " + str(code))
        return body

    def positions(self) -> dict[str, dict]:
        code, body = http_json("GET", API + "/v1/positions", self.auth)
        if code != 200:
            raise RuntimeError("positions http " + str(code))
        out = {}
        for item in body.get("items", []) if isinstance(body, dict) else []:
            qty = float(item.get("qty") or item.get("quantity") or 0.0)
            if qty != 0.0:
                out[str(item.get("symbol"))] = item
        return out

    def reconcile(self) -> None:
        """Adopt live positions and resume the tag counter from the tape."""
        code, body = http_json("GET", API + "/v1/orders?limit=100", self.auth)
        if code == 200 and isinstance(body, dict):
            items = body.get("items") or body.get("orders") or []
            fills = 0
            for it in items:
                cid = str(it.get("client_order_id") or "")
                if cid.startswith("mf1."):
                    try:
                        n = int(cid.rsplit(".", 1)[-1])
                        self.state["seq"] = max(self.state["seq"], n)
                    except ValueError:
                        pass
                if float(it.get("filled_qty") or 0.0) > 0:
                    fills += 1
            self.state["fills_est"] = max(self.state["fills_est"], fills)
            self.state["orders"] = max(self.state["orders"], len(items))
        live = self.positions()
        now = time.time()
        for sym, item in live.items():
            if sym not in self.state["positions"]:
                mark = float(item.get("mark_price") or 0.0)
                entry = float(item.get("avg_entry_price")
                              or item.get("entry_price") or mark or 0.0)
                self.state["positions"][sym] = {
                    "entry_price": entry, "peak_price": max(entry, mark),
                    "entry_ts": now, "adopted": True}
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
        self.state["orders"] += 1
        if float(order.get("filled_qty") or 0.0) > 0:
            self.state["fills_est"] += 1
        self._save_state()
        return order

    # -- market data -----------------------------------------------------------
    def bars(self, symbol: str) -> tuple[list[float], list[float], list[float]]:
        """1-minute bars, oldest first. Coinbase primary, Kraken fallback.

        predicted.gg serves no market quotes, so the signal reads a public
        spot feed; execution prices come from the venue's own fills.
        """
        url = ("https://api.exchange.coinbase.com/products/" + symbol
               + "/candles?granularity=60")
        code, body = http_json("GET", url, ["Accept: application/json",
                                            "User-Agent: harborlight-bot"])
        if code == 200 and isinstance(body, list) and len(body) >= 100:
            rows = list(reversed(body[-180:]))  # [time, low, high, open, close, vol]
            closes = [float(k[4]) for k in rows]
            highs = [float(k[2]) for k in rows]
            lows = [float(k[1]) for k in rows]
            return closes, highs, lows
        url = ("https://api.kraken.com/0/public/OHLC?pair=" + FEED[symbol]
               + "&interval=1")
        code, body = http_json("GET", url, ["Accept: application/json"])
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
        self.state["peak_equity"] = max(self.state["peak_equity"], equity)
        self.state["last_equity"] = equity
        live = self.positions()
        # Adopt anything new that appeared (e.g. fill after a restart).
        for sym, item in live.items():
            if sym not in self.state["positions"]:
                mark = float(item.get("mark_price") or 0.0)
                self.state["positions"][sym] = {
                    "entry_price": mark, "peak_price": mark,
                    "entry_ts": time.time(), "adopted": True}
                log("adopted mid-run position " + sym)
        gross = 0.0
        for sym, item in live.items():
            mark = float(item.get("mark_price") or 0.0)
            gross += abs(float(item.get("qty") or 0.0)) * mark / equity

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

        # Exits first: protecting a split beats opening a new position.
        for sym in list(live.keys()):
            meta = self.state["positions"].get(sym)
            price = prices.get(sym) or float(live[sym].get("mark_price") or 0.0)
            if not meta or price <= 0:
                continue
            meta["peak_price"] = max(meta.get("peak_price", 0.0), price)
            age_min = (time.time() - meta.get("entry_ts", time.time())) / 60.0
            reason = st.exit_reason(meta["entry_price"], meta["peak_price"],
                                    price, age_min,
                                    signals.get(sym) or st.evaluate([], [], []),
                                    now)
            if reason:
                qty = abs(float(live[sym].get("qty") or 0.0))
                self.place(sym, "sell", qty=qty)
                del self.state["positions"][sym]
                self.state["cooldown_until"][sym] = (
                    time.time() + st.COOLDOWN_MIN * 60)
                gross = max(0.0, gross - qty * price / equity)
                log("exit " + sym + ": " + reason)
                self._save_state()

        # Entries, strongest signal first.
        if st.entries_open(now, self.state["fills_est"]):
            ranked = sorted(signals.items(), key=lambda kv: -kv[1].score)
            for sym, sig in ranked:
                if sym in live or sig.score <= 0.0:
                    continue
                if time.time() < self.state["cooldown_until"].get(sym, 0):
                    continue
                frac = st.position_frac(sig, equity,
                                        self.state["start_equity"], gross)
                if frac <= 0.0:
                    continue
                notional = round(equity * frac, 2)
                order = self.place(sym, "buy", notional=notional)
                filled = float(order.get("filled_qty") or 0.0)
                price = prices.get(sym, 0.0)
                entry = price
                if filled > 0 and notional > 0:
                    entry = notional / filled if price == 0 else price
                self.state["positions"][sym] = {
                    "entry_price": entry, "peak_price": entry,
                    "entry_ts": time.time(), "adopted": False,
                    "kind": sig.kind, "score": sig.score}
                gross += frac
                log("entry " + sym + " " + sig.kind + " score="
                    + str(sig.score) + " frac=" + str(frac) + " "
                    + sig.reason)
                self._save_state()
        self._save_state()
        log("tick equity=%.2f gross=%.4f fills_est=%d orders=%d open=%s"
            % (equity, gross, self.state["fills_est"], self.state["orders"],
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
        self.reconcile()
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
