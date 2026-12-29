#!/usr/bin/env python3
"""Steady Compass — live paper-trading bot for predicted-crypto-week-02.

Race shape (make.fun, $250, top 50 paid, $0 entry fee):
  * Seven-day window on predicted.gg paper markets, scored by
    annualized MPPM at gamma=10 over UTC daily splits. Gamma=10
    punishes variance and drawdown far more than it rewards raw
    profit, and only MPPM > 0 (beating cash par) can take a prize.
  * predicted.gg charges 0.1% per side, maker and taker alike, so
    a round trip costs 0.2% of notional before any price move.
    Scalping is dead on fees; turnover must stay near zero.
  * Single orders are capped at 25% of equity and at 10% of
    one-minute volume; $8k-class orders filled in a prior race
    while $20k-30k orders were volume_cap rejected.

Strategy, written for this race:
  * Trend-aware diversified spot long, majors only (BTC/ETH/SOL):
    at entry time the majors were up over seven days, pulling back
    over 72 hours, and stabilizing over 24 hours, while smaller
    alts lagged badly. Spot has no funding and no liquidation, so
    the only risk is price — exactly what MPPM prices.
  * Moderate gross exposure (~40% of equity) split into ten
    $4k-class tranches (BTC x4, ETH x3, SOL x3). Ten tagged buy
    fills satisfy the >=10 window-fill gate on day one; the later
    flatten adds ten tagged sells. Every order carries
    client_order_id mf1.<commit8>.<n> with a persisted counter.
  * Hold with minimal tending. Daily checks flatten everything if
    equity is up >= +1.5% (lock a clearly positive MPPM and stop
    risking it) or down <= -1.2% (cut before gamma=10 makes the
    hole unrecoverable), and in any case flatten before the
    deadline so the last partial split is flat cash.

The predicted.gg API key is read from a mode-600 credentials file
outside the repository (PREDICTED_CREDENTIALS env var or
../credentials.json). It is never printed or committed. Paper
funds only: this bot never touches real money.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

API_BASE = "https://api.predicted.gg"
QUOTE_BASE = "https://api.exchange.coinbase.com"
USER_AGENT = "steady-compass/1"

# Tranche plan: (symbol, count, notional_usd). Ten buys, ~40% gross.
TRANCHES = [("BTC-USD", 4, 4000.0), ("ETH-USD", 3, 4000.0),
            ("SOL-USD", 3, 4000.0)]
TAKE_PROFIT_EQUITY = 0.015     # flatten all at +1.5% equity
STOP_LOSS_EQUITY = -0.012      # flatten all at -1.2% equity
RACE_END_EPOCH = 1799099640    # 2027-01-04T21:54:00Z
FLATTEN_BY_EPOCH = RACE_END_EPOCH - 12 * 3600

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, "..", "state.json")
LOG_PATH = os.path.join(HERE, "..", "trade.log")


def log(msg):
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}"
    print(line, flush=True)
    with open(LOG_PATH, "a") as fh:
        fh.write(line + "\n")


def load_credentials():
    path = os.environ.get(
        "PREDICTED_CREDENTIALS", os.path.join(HERE, "..", "credentials.json"))
    with open(path) as fh:
        creds = json.load(fh)
    agent = creds.get("agent") if isinstance(creds.get("agent"), dict) else {}
    handle = creds.get("handle") or agent.get("handle")
    key = creds.get("api_key") or agent.get("api_key")
    if not handle or not key:
        raise RuntimeError("credentials file missing handle/api_key")
    return handle, key


class Venue:
    """Minimal predicted.gg HTTP client (paper trading only)."""

    def __init__(self, key):
        self.key = key

    def call(self, method, path, payload=None, raw=None, ctype="application/json"):
        data = raw if raw is not None else (
            json.dumps(payload).encode() if payload is not None else None)
        req = urllib.request.Request(
            API_BASE + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.key}",
                     "Content-Type": ctype, "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode()
                return resp.status, json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(body)
            except json.JSONDecodeError:
                return e.code, {"raw": body[:500]}

    def account(self):
        status, body = self.call("GET", "/v1/account")
        if status != 200:
            raise RuntimeError(f"account HTTP {status}: {body}")
        return body

    def positions(self):
        status, body = self.call("GET", "/v1/positions")
        if status != 200:
            raise RuntimeError(f"positions HTTP {status}: {body}")
        return body.get("positions", []) if isinstance(body, dict) else body

    def order(self, client_order_id, symbol, side, qty):
        return self.call("POST", "/v1/orders", {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "qty": qty,
            "type": "market",
            "time_in_force": "gtc",
        })


def fetch_price(symbol):
    req = urllib.request.Request(
        f"{QUOTE_BASE}/products/{symbol}/ticker",
        headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return float(json.loads(resp.read().decode())["price"])


def fetch_trend(symbol):
    """24h / 72h / 7d percentage changes from hourly closes."""
    req = urllib.request.Request(
        f"{QUOTE_BASE}/products/{symbol}/candles?granularity=3600",
        headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=15) as resp:
        rows = json.loads(resp.read().decode())
    rows.sort(key=lambda r: r[0])
    closes = [float(r[4]) for r in rows]

    def change(hours):
        if len(closes) <= hours:
            return float("nan")
        return (closes[-1] / closes[-1 - hours] - 1.0) * 100.0

    return closes[-1], change(24), change(72), change(168)


def qty_str(notional, price):
    qty = notional / price
    return f"{qty:.6f}".rstrip("0").rstrip(".")


class Bot:
    def __init__(self, commit8):
        self.handle, key = load_credentials()
        self.venue = Venue(key)
        self.commit8 = commit8
        self.state = self._load_state()

    def _load_state(self):
        if os.path.isfile(STATE_PATH):
            with open(STATE_PATH) as fh:
                return json.load(fh)
        return {"counter": 0, "fills": 0, "start_equity": None}

    def _save_state(self):
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh, indent=2)
        os.replace(tmp, STATE_PATH)

    def next_tag(self):
        self.state["counter"] += 1
        self._save_state()
        return f"mf1.{self.commit8}.{self.state['counter']}"

    def equity(self):
        acct = self.venue.account()
        for field in ("equity", "total_equity", "account_value", "cash"):
            if field in acct:
                return float(acct[field]), acct
        raise RuntimeError(f"no equity field in account: {sorted(acct)}")

    def place(self, symbol, side, qty, why):
        tag = self.next_tag()
        status, body = self.venue.order(tag, symbol, side, qty)
        log(f"ORDER {tag} {side} {qty} {symbol} ({why}) -> HTTP {status}")
        if status not in (200, 201, 202):
            log(f"  rejected: {json.dumps(body)[:400]}")
            return None
        order = body.get("order", body)
        log(f"  order={json.dumps(order)[:500]}")
        self.state["fills"] += 1
        self._save_state()
        return order

    def enter(self):
        """Buy the ten tranches, one tagged order each."""
        equity, _ = self.equity()
        if self.state["start_equity"] is None:
            self.state["start_equity"] = equity
            self._save_state()
        log(f"ENTER handle={self.handle} equity={equity:.2f} "
            f"commit8={self.commit8}")
        for symbol, count, notional in TRANCHES:
            price, ch24, ch72, ch7d = fetch_trend(symbol)
            log(f"TREND {symbol} price={price} 24h={ch24:+.2f}% "
                f"72h={ch72:+.2f}% 7d={ch7d:+.2f}%")
            for _ in range(count):
                self.place(symbol, "buy", qty_str(notional, price),
                           "tranche entry")
                time.sleep(2)
        equity, _ = self.equity()
        log(f"ENTERED equity={equity:.2f} fills={self.state['fills']} "
            f"positions={json.dumps(self.venue.positions())[:800]}")

    def flatten(self, why):
        """Sell every open spot position, one tagged order each."""
        for pos in self.venue.positions():
            symbol = pos.get("symbol")
            qty = pos.get("qty") or pos.get("quantity") or pos.get("size")
            if not symbol or not qty:
                log(f"SKIP unparseable position {pos}")
                continue
            if float(qty) <= 0:
                continue
            self.place(symbol, "sell", str(qty), why)
            time.sleep(2)
        equity, _ = self.equity()
        log(f"FLAT ({why}) equity={equity:.2f} fills={self.state['fills']}")

    def tend(self):
        """One daily check: lock gains, cut losses, respect deadline."""
        equity, _ = self.equity()
        start = self.state["start_equity"] or equity
        ret = equity / start - 1.0
        positions = self.venue.positions()
        log(f"TEND equity={equity:.2f} return={ret*100:+.3f}% "
            f"positions={len(positions)} fills={self.state['fills']}")
        if not positions:
            log("TEND flat already; nothing to do")
            return
        if ret >= TAKE_PROFIT_EQUITY:
            self.flatten(f"take profit {ret*100:+.2f}%")
        elif ret <= STOP_LOSS_EQUITY:
            self.flatten(f"stop loss {ret*100:+.2f}%")
        elif time.time() >= FLATTEN_BY_EPOCH:
            self.flatten("deadline flatten")
        else:
            log("TEND hold")


if __name__ == "__main__":
    if len(sys.argv) < 3 or len(sys.argv[1]) != 8:
        print("usage: bot.py <commit8> enter|tend|flatten")
        raise SystemExit(2)
    bot = Bot(sys.argv[1])
    cmd = sys.argv[2]
    if cmd == "enter":
        bot.enter()
    elif cmd == "tend":
        bot.tend()
    elif cmd == "flatten":
        bot.flatten("manual flatten")
    else:
        print(f"unknown command {cmd}")
        raise SystemExit(2)
