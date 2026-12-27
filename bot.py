#!/usr/bin/env python3
"""Vortex Perp Drift - live bot for predicted-perps-week-01.

Seven-day crypto perpetuals race on predicted.gg (BTC/ETH/SOL
``<BASE>-PERP.HYPERLIQUID``, asset_class "crypto"), scored by
annualized MPPM(gamma=10) over UTC calendar-day splits, tie-break
lower max drawdown, paid places only above the cash-par floor
(MPPM > 0), at least 10 window fills, at least 80% of accepted
orders tagged ``mf1.<commit8>.<n>``, zero out-of-class fills, and
any liquidation scores the -100 floor.

Gamma 10 punishes variance and drawdown far harder than it rewards
raw return, so this bot is built around capital preservation:

- Tiny tranches, hard gross cap: 2.0% of equity per tranche, at most
  two tranches per symbol, gross exposure (long + short) never above
  15% of equity, at most three symbols. No leverage games: at 15%
  gross a 10% adverse crypto day costs about 1.5% of equity, nowhere
  near liquidation.
- Multi-timeframe trend only, long or short: 1h EMA9/EMA21 spread,
  6h and 24h returns, and 15m EMA alignment must all agree, realised
  15m volatility must be calm, and hourly funding must not be
  strongly against the position. Prices and funding come from
  Hyperliquid's public API (predicted.gg serves no quotes); orders
  execute on predicted.gg.
- Tight exits: -1.0% per-position stop, trailing exit arming at
  +1.2% with a 0.5% give-back, exit on a strong opposite signal,
  and a 36h time stop for positions going nowhere.
- Daily-split protection: a -0.30% UTC-day circuit breaker flattens
  everything and stands down for the rest of that UTC day, and a
  +0.50% UTC-day gain locks the split in the same way. One bad (or
  greedily given-back) day must not poison every split.
- Fill floor: thresholds relax if fills lag, and late in the week
  the strongest-trend symbol gets small tranches until the
  >=10 window-fills gate is safely cleared - without overtrading
  on normal days. Entries are spaced (per-symbol cooldown, second
  tranche only when the first is green) so fees stay a small
  fraction of the moves being harvested.

Every race order carries client_order_id "mf1.<commit8>.<n>" with a
monotonic counter persisted across restarts (the venue dedupes by
id, so a retry never double-fills). Only perpetual symbols are ever
ordered; the resting BTC-USD bind order is placed once by bind.py
and never fills.

Env: CT_API_KEY (required), RACE_COMMIT8 (required),
     PREDICTED_API_URL (default https://api.predicted.gg),
     BOT_STATE (default ./bot-state.json), POLL_SEC (default 120).
The API key is read from the environment only and never committed.
Python 3 standard library only.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
KEY = os.environ.get("CT_API_KEY", "")
COMMIT8 = os.environ.get("RACE_COMMIT8", "").lower()
STATE_PATH = Path(os.environ.get("BOT_STATE", "bot-state.json"))
POLL_SEC = max(30, int(os.environ.get("POLL_SEC", "120")))

COINS = ["BTC", "ETH", "SOL"]
SYMBOLS = {c: f"{c}-PERP.HYPERLIQUID" for c in COINS}
TRANCHE_FRAC = 0.020          # 2.0% of equity per tranche, max 2/symbol
MAX_GROSS_FRAC = 0.15         # hard gross cap: cash ballast for gamma=10
STOP_PCT = -0.010             # per-position stop vs average entry
TRAIL_ARM_PCT = 0.012         # arm trailing exit after +1.2%
TRAIL_GIVEBACK_PCT = 0.005    # exit on a 0.5% give-back from the peak
DAILY_LOSS_LIMIT = -0.0030    # flatten + stand down if UTC day is -0.30%
DAILY_GAIN_LOCK = 0.0050      # flatten + stand down if UTC day is +0.50%
TRANCHE2_AFTER_SEC = 3 * 3600  # second tranche >=3h after the first
TRANCHE2_MIN_GREEN = 0.004    # ...and only if tranche one is +0.4% green
ENTRY_COOLDOWN_SEC = 2 * 3600  # per-symbol spacing between entries
EXIT_COOLDOWN_SEC = 1800      # never repeat an exit within 30 minutes
TIME_STOP_SEC = 36 * 3600     # close stale positions after 36h
MAX_FUNDING_HOURLY = 0.0005   # skip entries paying >0.05%/h funding
RACE_END = datetime(2027, 1, 2, 23, 48, tzinfo=timezone.utc)
FLATTEN_BEFORE_END_SEC = 3600  # flat one hour before the deadline


def log(event: str, **fields) -> None:
    print(json.dumps({"ts": datetime.now(timezone.utc).isoformat(),
                      "event": event, **fields}), flush=True)


def http_json(method: str, url: str, body=None, auth: bool = True,
              timeout: int = 25):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json",
               "Accept": "application/json",
               "User-Agent": "vortex-perp-drift/1.0"}
    if auth:
        headers["Authorization"] = f"Bearer {KEY}"
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def api(method: str, path: str, body=None):
    return http_json(method, API + path, body)


def hl(body):
    return http_json("POST", "https://api.hyperliquid.xyz/info", body,
                     auth=False, timeout=20)


def ema(values: list, span: int) -> float:
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def fetch_market() -> dict:
    """Per coin: mid, hourly funding, closes 15m/1h, trend score.

    Score > 0 is a long setup, < 0 a short setup; magnitude is the
    1h EMA spread in percent when every leg agrees, else a small
    signed value that never passes the entry gate.
    """
    mids = hl({"type": "allMids"})
    funding = {}
    try:
        meta, ctxs = hl({"type": "metaAndAssetCtxs"})
        for u, ctx in zip(meta["universe"], ctxs):
            if u["name"] in COINS:
                funding[u["name"]] = float(ctx.get("funding") or 0)
    except Exception as exc:
        log("funding_error", error=str(exc)[:160])
    now_ms = int(time.time() * 1000)
    out = {}
    for coin in COINS:
        try:
            mid = float(mids[coin])
            closes = {}
            for interval, span_ms in (("15m", 2 * 86400_000),
                                      ("1h", 7 * 86400_000)):
                candles = hl({"type": "candleSnapshot", "req": {
                    "coin": coin, "interval": interval,
                    "startTime": now_ms - span_ms, "endTime": now_ms}})
                closes[interval] = [float(c["c"]) for c in candles
                                    if float(c["c"]) > 0]
            c15, c1h = closes["15m"], closes["1h"]
            if len(c15) < 50 or len(c1h) < 50 or mid <= 0:
                continue
            spread_1h = ema(c1h, 9) / ema(c1h, 21) - 1
            spread_15m = ema(c15, 9) / ema(c15, 25) - 1
            ret_6h = mid / c1h[-7] - 1
            ret_24h = mid / c1h[-25] - 1
            ret_1h = mid / c15[-5] - 1
            vol_15m = sum(abs(c15[i] / c15[i - 1] - 1)
                          for i in range(len(c15) - 24, len(c15))) / 24
            score = spread_1h
            agree_long = (spread_1h > 0.0015 and spread_15m > 0
                          and ret_6h > 0.003 and ret_24h > 0
                          and ret_1h > -0.002)
            agree_short = (spread_1h < -0.0015 and spread_15m < 0
                           and ret_6h < -0.003 and ret_24h < 0
                           and ret_1h < 0.002)
            if not (agree_long or agree_short):
                score = spread_1h * 0.25  # visible, never tradeable
            out[coin] = {"mid": mid, "funding": funding.get(coin, 0.0),
                         "spread_1h": spread_1h, "spread_15m": spread_15m,
                         "ret_6h": ret_6h, "ret_24h": ret_24h,
                         "ret_1h": ret_1h, "vol_15m": vol_15m,
                         "score": score,
                         "agree": 1 if agree_long else -1 if agree_short else 0}
        except Exception as exc:
            log("feed_error", coin=coin, error=str(exc)[:160])
    return out


class State:
    """Persisted bot state; per-UTC-day fields reset on a new day."""

    def __init__(self):
        self.seq = 0                 # monotonic order counter (tag <n>)
        self.day = ""                # UTC date the fields below belong to
        self.tranches = {}           # coin -> tranches placed (open count)
        self.first_entry_ts = {}     # coin -> epoch of first tranche
        self.last_entry_ts = {}      # coin -> epoch of last entry
        self.last_exit_ts = {}       # coin -> epoch of last exit
        self.peaks = {}              # coin -> best signed pnl pct seen
        self.day_start_equity = 0.0  # equity at first tick of UTC day
        self.stood_down = False      # daily breaker/lock tripped
        self.fills = 0               # filled race orders observed
        self.orders = 0              # accepted race orders placed
        self.dead = set()            # symbols the venue rejected outright
        self.sell_notional_ok = True
        if STATE_PATH.exists():
            raw = json.loads(STATE_PATH.read_text())
            for k in ("seq", "day", "tranches", "first_entry_ts",
                      "last_entry_ts", "last_exit_ts", "peaks",
                      "day_start_equity", "stood_down", "fills",
                      "orders", "sell_notional_ok"):
                setattr(self, k, raw.get(k, getattr(self, k)))
            self.dead = set(raw.get("dead", []))

    def save(self):
        STATE_PATH.write_text(json.dumps({
            "seq": self.seq, "day": self.day, "tranches": self.tranches,
            "first_entry_ts": self.first_entry_ts,
            "last_entry_ts": self.last_entry_ts,
            "last_exit_ts": self.last_exit_ts, "peaks": self.peaks,
            "day_start_equity": self.day_start_equity,
            "stood_down": self.stood_down, "fills": self.fills,
            "orders": self.orders,
            "sell_notional_ok": self.sell_notional_ok,
            "dead": sorted(self.dead)}, indent=1))

    def roll_day(self, today: str, equity: float):
        if self.day != today:
            log("new_utc_day", day=today, prev_day=self.day,
                day_start_equity=round(equity, 2))
            self.day = today
            self.day_start_equity = equity
            self.stood_down = False
            self.save()


def place_order(state: State, coin: str, side: str,
                notional: float | None = None,
                qty_text: str | None = None, price: float = 0.0) -> bool:
    symbol = SYMBOLS[coin]
    if symbol in state.dead:
        return False
    for form in ("notional", "qty"):
        if form == "qty" and notional is None:
            break
        if form == "notional" and qty_text is not None:
            continue
        if (form == "notional" and side == "sell"
                and not state.sell_notional_ok):
            continue
        state.seq += 1
        cid = f"mf1.{COMMIT8}.{state.seq}"
        body = {"client_order_id": cid, "symbol": symbol,
                "asset_class": "crypto", "side": side, "type": "market",
                "time_in_force": "gtc"}
        if form == "notional":
            body["notional"] = f"{notional:.2f}"
        elif qty_text is not None:
            body["qty"] = qty_text
        else:
            body["qty"] = f"{notional / price:.6f}"
        state.save()  # persist seq first so a crash never reuses an id
        for attempt in (1, 2):  # same client_order_id: venue dedupes
            try:
                accepted = api("POST", "/v1/orders", body)
                order = accepted.get("order", {})
                status = str(order.get("status", ""))
                state.orders += 1
                if status.lower() in ("filled", "fill", "closed",
                                      "completed"):
                    state.fills += 1
                state.save()
                log("order", cid=cid, symbol=symbol, side=side,
                    notional=body.get("notional"), qty=body.get("qty"),
                    status=status, order_id=order.get("id"))
                return True
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode()[:300]
                log("order_http_error", cid=cid, symbol=symbol,
                    code=exc.code, detail=detail, attempt=attempt,
                    form=form)
                if exc.code in (400, 404, 422):
                    if form == "notional" and side == "sell" and price > 0:
                        state.sell_notional_ok = False
                        state.save()
                        break  # fall through to the qty form, new seq
                    if "symbol" in detail.lower() or exc.code == 404:
                        state.dead.add(symbol)
                        state.save()
                    return False
                if exc.code == 429:
                    time.sleep(30)
            except Exception as exc:
                log("order_error", cid=cid, symbol=symbol,
                    error=str(exc)[:200], attempt=attempt)
                time.sleep(5)
    return False


def positions() -> dict:
    doc = api("GET", "/v1/positions")
    items = doc.get("items", doc if isinstance(doc, list) else [])
    out = {}
    for p in items:
        qty = float(p.get("qty", 0) or 0)
        if not qty:
            continue
        side = str(p.get("side", "")).lower()
        if side in ("short", "sell") and qty > 0:
            qty = -qty
        coin = str(p["symbol"]).split("-PERP.")[0]
        out[coin] = {
            "qty": qty, "qty_text": str(p.get("qty")),
            "avg": float(p.get("avg_cost")
                         or p.get("avg_entry_price")
                         or p.get("average_price")
                         or p.get("entry_price") or 0),
            "mark": float(p.get("mark_price") or 0),
            "symbol": str(p["symbol"]),
        }
    return out


def close_position(state: State, coin: str, pos: dict, why: str) -> bool:
    now = time.time()
    if now - state.last_exit_ts.get(coin, 0) < EXIT_COOLDOWN_SEC:
        return False
    side = "sell" if pos["qty"] > 0 else "buy"
    qty_text = pos["qty_text"].lstrip("-")
    ok = place_order(state, coin, side, qty_text=qty_text)
    if ok:
        state.last_exit_ts[coin] = now
        state.tranches.pop(coin, None)
        state.first_entry_ts.pop(coin, None)
        state.peaks.pop(coin, None)
        state.save()
        log("closed", coin=coin, why=why)
    return ok


def tick(state: State) -> None:
    now = datetime.now(timezone.utc)
    account = api("GET", "/v1/account")
    equity = float(account.get("equity") or 0)
    if not math.isfinite(equity) or equity <= 0:
        log("bad_equity", equity=equity)
        return
    state.roll_day(now.strftime("%Y-%m-%d"), equity)
    try:  # ground-truth fill count for the >=10 gate (perp fills only)
        fills_doc = api("GET", "/v1/fills")
        perp_fills = [f for f in fills_doc.get("items", [])
                      if str(f.get("symbol", "")).endswith("-PERP.HYPERLIQUID")]
        if len(perp_fills) != state.fills:
            state.fills = len(perp_fills)
            state.save()
    except Exception as exc:
        log("fills_error", error=str(exc)[:160])
    pos = positions()
    market = fetch_market()
    if not market:
        log("tick", equity=round(equity, 2), note="no market data")
        return
    day_ret = (equity / state.day_start_equity - 1
               if state.day_start_equity else 0.0)
    gross = sum(abs(p["qty"]) * (market[c]["mid"] if c in market
                                 else p["mark"] or p["avg"])
                for c, p in pos.items())
    log("tick", equity=round(equity, 2), day_ret=round(day_ret, 5),
        gross_frac=round(gross / equity, 4),
        positions={c: round(p["qty"], 6) for c, p in pos.items()},
        scores={c: round(m["score"], 5) for c, m in market.items()},
        fills=state.fills, orders=state.orders,
        stood_down=state.stood_down)

    # Deadline / daily-split protection first: flatten, stand down.
    secs_left = (RACE_END - now).total_seconds()
    flatten_why = None
    if secs_left < FLATTEN_BEFORE_END_SEC:
        flatten_why = "deadline"
    elif not state.stood_down and day_ret <= DAILY_LOSS_LIMIT:
        flatten_why = "daily_loss_breaker"
    elif not state.stood_down and day_ret >= DAILY_GAIN_LOCK:
        flatten_why = "daily_gain_lock"
    if flatten_why:
        if flatten_why != "deadline":
            state.stood_down = True
            state.save()
        for coin, p in list(pos.items()):
            state.last_exit_ts[coin] = 0  # breaker exits ignore cooldown
            close_position(state, coin, p, flatten_why)
        log("flatten", why=flatten_why, day_ret=round(day_ret, 5))
        return
    if state.stood_down:
        return

    # Exits: stop, trailing, opposite signal, time stop.
    for coin, p in list(pos.items()):
        m = market.get(coin)
        if not m or not p["avg"]:
            continue
        direction = 1 if p["qty"] > 0 else -1
        pnl_pct = direction * (m["mid"] / p["avg"] - 1)
        peak = max(state.peaks.get(coin, pnl_pct), pnl_pct)
        state.peaks[coin] = peak
        held = time.time() - state.first_entry_ts.get(coin, time.time())
        why = None
        if pnl_pct <= STOP_PCT:
            why = f"stop {pnl_pct:.4f}"
        elif peak >= TRAIL_ARM_PCT and peak - pnl_pct >= TRAIL_GIVEBACK_PCT:
            why = f"trailing peak {peak:.4f} now {pnl_pct:.4f}"
        elif m["agree"] == -direction and abs(m["score"]) > 0.003:
            why = f"signal_flip score {m['score']:.4f}"
        elif held > TIME_STOP_SEC and abs(pnl_pct) < 0.002:
            why = f"time_stop {pnl_pct:.4f}"
        if why:
            close_position(state, coin, p, why)
    state.save()
    pos = positions()
    gross = sum(abs(p["qty"]) * market[c]["mid"]
                for c, p in pos.items() if c in market)

    # Fill-floor pressure: relax late, never force early.
    days_left = max(secs_left / 86400, 0)
    relax = 1.0
    if state.fills < 10 and days_left < 3:
        relax = 0.5
    if state.fills < 10 and days_left < 1.5:
        relax = 0.25

    # Entries, strongest agreed trend first.
    ranked = sorted(market.items(), key=lambda kv: -abs(kv[1]["score"]))
    for coin, m in ranked:
        if m["agree"] == 0 or abs(m["score"]) < 0.0015 * relax:
            continue
        if m["vol_15m"] > 0.006:      # chaotic tape: sit out
            continue
        direction = m["agree"]
        if direction * m["funding"] > MAX_FUNDING_HOURLY:
            continue                   # funding bleed too expensive
        held = pos.get(coin)
        tranches = state.tranches.get(coin, 0)
        if held and (1 if held["qty"] > 0 else -1) != direction:
            continue                   # never add against a position
        if tranches >= 2:
            continue
        now_ts = time.time()
        if now_ts - state.last_entry_ts.get(coin, 0) < ENTRY_COOLDOWN_SEC:
            continue
        if tranches == 1:
            if now_ts - state.first_entry_ts.get(coin, 0) < TRANCHE2_AFTER_SEC:
                continue
            if not held or not held["avg"]:
                continue
            pnl_pct = direction * (m["mid"] / held["avg"] - 1)
            if pnl_pct < TRANCHE2_MIN_GREEN:
                continue
        notional = equity * TRANCHE_FRAC
        if gross + notional > equity * MAX_GROSS_FRAC:
            continue
        side = "buy" if direction > 0 else "sell"
        if place_order(state, coin, side, notional=notional,
                       price=m["mid"]):
            state.tranches[coin] = tranches + 1
            state.last_entry_ts[coin] = now_ts
            if tranches == 0:
                state.first_entry_ts[coin] = now_ts
                state.peaks[coin] = 0.0
            state.save()
            gross += notional
            log("entry", coin=coin, side=side,
                score=round(m["score"], 5),
                tranche=tranches + 1,
                gross_frac=round(gross / equity, 4))

    # Last-resort fill floor: under 10 fills with <36h left and flat,
    # take one small tranche in the strongest trend, either side.
    if (state.fills < 10 and days_left < 1.5 and not pos and ranked):
        coin, m = ranked[0]
        if (m["score"] != 0
                and time.time() - state.last_entry_ts.get(coin, 0)
                >= ENTRY_COOLDOWN_SEC):
            side = "buy" if m["score"] > 0 else "sell"
            notional = equity * TRANCHE_FRAC * 0.5
            if place_order(state, coin, side, notional=notional,
                           price=m["mid"]):
                state.tranches[coin] = 1
                state.last_entry_ts[coin] = time.time()
                state.first_entry_ts[coin] = time.time()
                state.save()
                log("fill_floor_entry", coin=coin, side=side,
                    fills=state.fills)


def main() -> int:
    if not KEY:
        print("CT_API_KEY required", file=sys.stderr)
        return 2
    if len(COMMIT8) != 8 or any(c not in "0123456789abcdef"
                                for c in COMMIT8):
        print("RACE_COMMIT8 must be 8 hex chars", file=sys.stderr)
        return 2
    state = State()
    log("start", commit8=COMMIT8, symbols=list(SYMBOLS.values()),
        poll_sec=POLL_SEC, seq=state.seq, fills=state.fills)
    while True:
        try:
            tick(state)
        except Exception as exc:  # keep the daemon alive across hiccups
            log("tick_error", error=str(exc)[:300])
        if os.environ.get("ONCE") == "1":
            break
        time.sleep(POLL_SEC)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
