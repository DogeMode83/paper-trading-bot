#!/usr/bin/env python3
"""
24/7 Cloud Paper-Trading Fleet + Robinhood MCP Graduation Bridge (Zero Dependencies)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sqlite3
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

WATCHLIST = ["AAPL", "NVDA", "AMD", "PLTR", "SOFI", "SPY"]
STOCK_PROFILES = {
    "SPY": {"price": 595.0, "drift": 0.11, "vol": 0.16},
    "AAPL": {"price": 238.0, "drift": 0.12, "vol": 0.24},
    "NVDA": {"price": 142.0, "drift": 0.24, "vol": 0.46},
    "AMD": {"price": 134.0, "drift": 0.16, "vol": 0.42},
    "PLTR": {"price": 66.0, "drift": 0.22, "vol": 0.52},
    "SOFI": {"price": 16.5, "drift": 0.15, "vol": 0.48},
}
BOT_SPECS = [
    {
        "bot_id": "bot-day-momentum",
        "name": "Day Momentum Bot",
        "strategy": "day_momentum",
        "mcp_ready": True,
        "desc": "Fast US stock momentum day trader (EMA 5/13 breakout, -3.5% / +7.5% exits)",
        "sl_stock": 0.035, "tp_stock": 0.075, "sl_opt": 0.35, "tp_opt": 0.65,
    },
    {
        "bot_id": "bot-any-options",
        "name": "All-Options Bot",
        "strategy": "any_options",
        "mcp_ready": True,
        "desc": "Trades any single-leg options (long calls & long puts in MCP mode)",
        "sl_stock": 0.06, "tp_stock": 0.14, "sl_opt": 0.35, "tp_opt": 0.65,
    },
    {
        "bot_id": "bot-bullish-options",
        "name": "Bullish Options Bot",
        "strategy": "bullish_options",
        "mcp_ready": True,
        "desc": "Strictly bullish long calls on breakouts (MCP-compatible)",
        "sl_stock": 0.06, "tp_stock": 0.14, "sl_opt": 0.35, "tp_opt": 0.70,
    },
    {
        "bot_id": "bot-bearish-options",
        "name": "Bearish Options Bot",
        "strategy": "bearish_options",
        "mcp_ready": True,
        "desc": "Strictly bearish long puts on breakdowns & overbought upper-BB fades",
        "sl_stock": 0.06, "tp_stock": 0.14, "sl_opt": 0.35, "tp_opt": 0.70,
    },
    {
        "bot_id": "bot-omni",
        "name": "Omni All-Trades Bot",
        "strategy": "omni",
        "mcp_ready": True,
        "desc": "Adaptive everything bot (stocks, long calls & long puts in MCP mode)",
        "sl_stock": 0.055, "tp_stock": 0.13, "sl_opt": 0.35, "tp_opt": 0.65,
    },
]
SQRT_2PI = math.sqrt(2.0 * math.pi)


class RobinhoodMCPAdapter:
    """Safe-by-default Robinhood Agentic Trading MCP bridge (locked OFF until armed in Secrets)."""

    def __init__(self, audit_log: Path) -> None:
        self.endpoint = os.environ.get("ROBINHOOD_MCP_URL", "https://agent.robinhood.com/mcp/trading").strip()
        self.token = os.environ.get("ROBINHOOD_MCP_TOKEN", "").strip()
        self.account_number = os.environ.get("ROBINHOOD_ACCOUNT_NUMBER", "").strip()
        self.broker_mode = os.environ.get("BROKER_MODE", "paper").strip().lower()
        self.live_enabled = os.environ.get("LIVE_TRADING_ENABLED", "false").strip().lower() == "true"
        self.active_live_bot = os.environ.get("ACTIVE_LIVE_BOT", "").strip()
        self.max_order_usd = float(os.environ.get("MAX_LIVE_ORDER_USD", "100.0"))
        self.audit_log = audit_log

    @property
    def is_live_armed(self) -> bool:
        return bool(self.broker_mode == "robinhood_mcp" and self.live_enabled and self.token and self.account_number)

    def maybe_mirror_order(self, bot_id: str, order: dict, is_closing: bool = False) -> dict | None:
        if not self.is_live_armed:
            return None
        if self.active_live_bot and bot_id != self.active_live_bot:
            return None

        asset_type, side = order["asset_type"], order["side"]
        qty, px = float(order["quantity"]), float(order.get("filled_price") or 0.0)
        notional = qty * px * (100 if asset_type == "option" else 1)

        if side == "sell" and not is_closing:
            self._audit({"bot_id": bot_id, "status": "blocked_short", "order": order})
            return {"status": "blocked_short"}

        if side == "buy" and notional > self.max_order_usd:
            if asset_type == "stock" and px > 0:
                qty = max(0.01, round(self.max_order_usd / px, 4))
            else:
                self._audit({"bot_id": bot_id, "status": "blocked_cap", "notional": notional, "cap": self.max_order_usd, "order": order})
                return {"status": "blocked_cap"}

        tool_name = "place_equity_order" if asset_type == "stock" else "place_option_order"
        rpc_payload = {
            "jsonrpc": "2.0",
            "id": f"rh-{uuid.uuid4().hex[:8]}",
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": {
                    "account_number": self.account_number,
                    "symbol": order["symbol"],
                    "side": side,
                    "quantity": qty,
                    "order_type": "market",
                    "time_in_force": "gfd",
                },
            },
        }
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(rpc_payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                res = {"status": "sent", "http": 200, "response": resp.read().decode("utf-8", errors="replace")[:400]}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            res = {"status": "error", "error": str(exc)}
        self._audit({"timestamp": datetime.now(timezone.utc).isoformat(), "bot_id": bot_id, "order": order, "mcp_result": res})
        return res

    def _audit(self, rec: dict) -> None:
        self.audit_log.parent.mkdir(parents=True, exist_ok=True)
        with self.audit_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black_scholes(spot: float, strike: float, t_years: float, rate: float, vol: float, opt_type: str) -> tuple[float, float]:
    t, sigma = max(t_years, 0.0), max(vol, 1e-4)
    if t <= 1e-7:
        intr = max(spot - strike, 0.0) if opt_type == "call" else max(strike - spot, 0.0)
        delta = (1.0 if spot > strike else 0.0) if opt_type == "call" else (-1.0 if spot < strike else 0.0)
        return round(intr, 4), delta
    sqrt_t = math.sqrt(t)
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
    d2, disc = d1 - sigma * sqrt_t, math.exp(-rate * t)
    if opt_type == "call":
        return max(0.01, round(spot * norm_cdf(d1) - strike * disc * norm_cdf(d2), 4)), round(norm_cdf(d1), 4)
    return max(0.01, round(strike * disc * norm_cdf(-d2) - spot * norm_cdf(-d1), 4)), round(norm_cdf(d1) - 1.0, 4)


def build_option_chain(underlying: str, spot: float, as_of: date, vol: float, target_dte: int = 30) -> list[dict]:
    start = as_of + timedelta(days=max(5, target_dte - 3))
    exp = start + timedelta(days=(4 - start.weekday()) % 7)
    t_years = max((exp - as_of).days, 1) / 365.0
    step = 1.0 if spot < 25 else (2.5 if spot < 100 else (5.0 if spot < 300 else 10.0))
    atm = round(spot / step) * step
    chain = []
    for i in range(-4, 5):
        strike = round(atm + i * step, 2)
        if strike <= 0:
            continue
        m = (strike - spot) / spot
        iv = max(0.10, vol * (1.0 - 0.35 * m + 0.60 * m * m))
        for opt_type in ("call", "put"):
            theo, delta = black_scholes(spot, strike, t_years, 0.042, iv, opt_type)
            half = max(0.02, round(theo * (0.015 + 0.05 * abs(m)), 2))
            bid = max(0.01, round(theo - half, 2))
            ask = round(max(bid + 0.02, theo + half), 2)
            occ = f"{underlying.upper()}{exp.strftime('%y%m%d')}{'C' if opt_type == 'call' else 'P'}{int(round(strike * 1000)):08d}"
            chain.append({"symbol": occ, "underlying": underlying.upper(), "option_type": opt_type, "strike": strike, "expiration": exp.isoformat(), "bid": bid, "ask": ask, "delta": delta})
    return chain


def pick_option(chain: list[dict], opt_type: str, target_delta: float = 0.45) -> dict | None:
    cands = [c for c in chain if c["option_type"] == opt_type and c["ask"] > 0.05]
    return min(cands, key=lambda c: abs(abs(c["delta"]) - abs(target_delta))) if cands else None


def calc_ema(vals: list[float], period: int) -> list[float]:
    k, out = 2.0 / (period + 1.0), [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def calc_rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    avg_g = sum(max(d, 0.0) for d in deltas[:period]) / period
    avg_l = sum(max(-d, 0.0) for d in deltas[:period]) / period
    for d in deltas[period:]:
        avg_g = (avg_g * (period - 1) + max(d, 0.0)) / period
        avg_l = (avg_l * (period - 1) + max(-d, 0.0)) / period
    return 100.0 if avg_l <= 1e-12 else round(100.0 - 100.0 / (1.0 + avg_g / avg_l), 2)


def calc_bb(closes: list[float], period: int = 20) -> tuple[float, float, float]:
    w = closes[-min(len(closes), period):]
    mid = sum(w) / len(w)
    std = math.sqrt(sum((x - mid) ** 2 for x in w) / len(w))
    return mid - 2.0 * std, mid, mid + 2.0 * std


def calc_vol(closes: list[float]) -> float:
    w = closes[-21:]
    rets = [math.log(w[i] / w[i - 1]) for i in range(1, len(w)) if w[i - 1] > 0 and w[i] > 0]
    if len(rets) < 2:
        return 0.30
    mu = sum(rets) / len(rets)
    var = sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)
    return max(0.12, min(1.2, math.sqrt(var) * math.sqrt(252.0)))


class CloudMarketFeed:
    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self.state: dict[str, dict] = {}
        if state_path.exists():
            try:
                self.state = json.loads(state_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.state = {}

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state), encoding="utf-8")

    def _seed(self, sym: str) -> dict:
        sym = sym.upper()
        if sym in self.state and self.state[sym].get("bars"):
            return self.state[sym]
        prof = STOCK_PROFILES.get(sym, {"price": 150.0, "drift": 0.12, "vol": 0.30})
        rng = random.Random(42 + sum((i + 1) * ord(c) for i, c in enumerate(sym)))
        px, dt = prof["price"] * rng.uniform(0.90, 1.02), 1.0 / 252.0
        bars, now = [], datetime.now(timezone.utc)
        drift, vol = prof["drift"], prof["vol"]
        for i in range(120):
            if i % 20 == 0:
                reg = rng.choice(["bull", "bull", "chop", "pullback"])
                drift = prof["drift"] + 0.16 if reg == "bull" else (-0.20 if reg == "pullback" else 0.02)
            ret = (drift - 0.5 * vol * vol) * dt + vol * math.sqrt(dt) * rng.gauss(0.0, 1.0)
            c = max(2.0, px * math.exp(ret))
            span = abs(rng.gauss(0.0, vol * math.sqrt(dt) * 0.6))
            bars.append([(now - timedelta(days=120 - i)).isoformat(), round(px, 2), round(max(px, c) * (1 + span), 2), round(max(1.0, min(px, c) * (1 - span)), 2), round(c, 2), int(rng.uniform(9e6, 42e6))])
            px = c
        self.state[sym] = {"drift": drift, "vol": vol, "step": 0, "bars": bars}
        self._save()
        return self.state[sym]

    def advance(self, symbols: list[str], use_yahoo: bool = False) -> None:
        now_iso, dt = datetime.now(timezone.utc).isoformat(), 1.0 / 252.0
        for raw in symbols:
            sym = raw.upper()
            entry = self._seed(sym)
            if use_yahoo:
                try:
                    req = urllib.request.Request(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=6mo&interval=1d", headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req, timeout=3.0) as resp:
                        res = json.loads(resp.read().decode("utf-8"))["chart"]["result"][0]
                    q = res["indicators"]["quote"][0]
                    bars = [[datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(), round(float(o), 2), round(float(h), 2), round(float(l), 2), round(float(c), 2), int(v or 0)] for ts, o, h, l, c, v in zip(res["timestamp"], q["open"], q["high"], q["low"], q["close"], q["volume"]) if None not in (o, h, l, c)]
                    if len(bars) >= 30:
                        entry["bars"] = bars[-200:]
                        continue
                except (urllib.error.URLError, TimeoutError, KeyError, ValueError, OSError):
                    pass
            prof = STOCK_PROFILES.get(sym, {"price": 150.0, "drift": 0.12, "vol": 0.30})
            entry["step"] = int(entry.get("step", 0)) + 1
            if entry["step"] % 10 == 0:
                reg = random.choice(["bull", "bull", "chop", "pullback"])
                entry["drift"] = prof["drift"] + 0.18 if reg == "bull" else (-0.22 if reg == "pullback" else 0.02)
                entry["vol"] = prof["vol"] * (1.25 if reg == "pullback" else 0.95)
            drift, vol, prev = float(entry["drift"]), float(entry["vol"]), float(entry["bars"][-1][4])
            ret = (drift - 0.5 * vol * vol) * dt + vol * math.sqrt(dt) * random.gauss(0.0, 1.0)
            o = prev * (1.0 + random.gauss(0.0, vol * math.sqrt(dt) * 0.15))
            c = max(2.0, o * math.exp(ret))
            span = abs(random.gauss(0.0, vol * math.sqrt(dt) * 0.6))
            entry["bars"].append([now_iso, round(o, 2), round(max(o, c) * (1 + span), 2), round(max(1.0, min(o, c) * (1 - span)), 2), round(c, 2), int(random.uniform(9e6, 48e6))])
            entry["bars"] = entry["bars"][-220:]
        self._save()

    def bars(self, sym: str) -> list[list]:
        return self._seed(sym)["bars"]

    def last(self, sym: str) -> float:
        return float(self.bars(sym)[-1][4])


class CloudPaperDB:
    def __init__(self, db_path: Path, starting_cash: float = 10_000.0) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), timeout=15.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                account_id TEXT PRIMARY KEY, name TEXT, starting_cash REAL, cash REAL, realized_pnl REAL DEFAULT 0.0, peak_equity REAL
            );
            CREATE TABLE IF NOT EXISTS positions (
                account_id TEXT, symbol TEXT, asset_type TEXT, quantity REAL, avg_price REAL, current_price REAL,
                multiplier INTEGER, underlying TEXT, option_type TEXT, strike REAL, expiration TEXT,
                PRIMARY KEY (account_id, symbol)
            );
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY, account_id TEXT, timestamp TEXT, symbol TEXT, asset_type TEXT,
                side TEXT, quantity REAL, filled_price REAL, realized_pnl REAL, status TEXT, reason TEXT
            );
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT, cycle INTEGER, equities_json TEXT
            );
            """
        )
        with self.conn:
            for s in BOT_SPECS:
                if not self.conn.execute("SELECT 1 FROM accounts WHERE account_id=?", (s["bot_id"],)).fetchone():
                    self.conn.execute("INSERT INTO accounts VALUES (?, ?, ?, ?, 0.0, ?)", (s["bot_id"], s["name"], starting_cash, starting_cash, starting_cash))

    def close(self) -> None:
        self.conn.close()

    def positions(self, bot_id: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM positions WHERE account_id=? ORDER BY symbol", (bot_id,)).fetchall()]

    def summary(self, bot_id: str) -> dict:
        row = self.conn.execute("SELECT * FROM accounts WHERE account_id=?", (bot_id,)).fetchone()
        pos = self.positions(bot_id)
        mv = sum(p["quantity"] * p["current_price"] * p["multiplier"] for p in pos)
        unreal = sum((p["current_price"] - p["avg_price"]) * p["quantity"] * p["multiplier"] for p in pos)
        reserved = sum(abs(p["quantity"]) * (p["strike"] or 0.0) * p["multiplier"] for p in pos if p["asset_type"] == "option" and p["quantity"] < 0 and p["option_type"] == "put")
        cash = float(row["cash"])
        equity = cash + mv
        start = float(row["starting_cash"])
        peak = max(float(row["peak_equity"] or start), equity)
        if peak > float(row["peak_equity"] or 0):
            with self.conn:
                self.conn.execute("UPDATE accounts SET peak_equity=? WHERE account_id=?", (round(peak, 2), bot_id))
        dd_pct = ((equity - peak) / peak) * 100.0 if peak > 0 else 0.0
        return {
            "bot_id": bot_id, "name": row["name"], "starting_cash": start, "cash": round(cash, 2),
            "equity": round(equity, 2), "buying_power": round(max(0.0, cash - reserved), 2),
            "realized_pnl": round(float(row["realized_pnl"]), 2), "unrealized_pnl": round(unreal, 2),
            "return_pct": round(((equity - start) / start) * 100.0, 2) if start > 0 else 0.0,
            "drawdown_pct": round(dd_pct, 2), "positions": pos,
        }

    def submit(self, bot_id: str, symbol: str, asset_type: str, side: str, qty: float, market_price: float, reason: str, mcp: RobinhoodMCPAdapter, underlying: str | None = None, option_type: str | None = None, strike: float | None = None, expiration: str | None = None) -> dict | None:
        mult = 100 if asset_type == "option" else 1
        slip = 0.004 if asset_type == "option" else 0.0005
        fill = round(market_price * (1 + slip) if side == "buy" else max(0.0, market_price * (1 - slip)), 4)
        acct = self.summary(bot_id)
        existing = self.conn.execute("SELECT * FROM positions WHERE account_id=? AND symbol=?", (bot_id, symbol)).fetchone()
        signed = qty if side == "buy" else -qty
        cash_delta = -signed * fill * mult

        if qty <= 0 or (cash_delta < 0 and acct["buying_power"] + cash_delta < -1e-6):
            return None
        if asset_type == "option" and side == "sell" and option_type == "put" and (existing is None or existing["quantity"] <= 0):
            if acct["buying_power"] < qty * (strike or 0.0) * 100:
                return None

        is_closing = bool(existing is not None and ((existing["quantity"] > 0 and signed < 0) or (existing["quantity"] < 0 and signed > 0)))
        realized, oid, ts = 0.0, f"ord-{uuid.uuid4().hex[:8]}", datetime.now(timezone.utc).isoformat()
        with self.conn:
            if existing is None:
                self.conn.execute("INSERT INTO positions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (bot_id, symbol, asset_type, signed, fill, fill, mult, underlying or symbol, option_type, strike, expiration))
            else:
                old_q, old_avg = float(existing["quantity"]), float(existing["avg_price"])
                new_q = old_q + signed
                if (old_q > 0 and signed > 0) or (old_q < 0 and signed < 0):
                    new_avg = (abs(old_q) * old_avg + abs(signed) * fill) / (abs(old_q) + abs(signed))
                    self.conn.execute("UPDATE positions SET quantity=?, avg_price=?, current_price=? WHERE account_id=? AND symbol=?", (new_q, round(new_avg, 4), fill, bot_id, symbol))
                else:
                    closed = min(abs(old_q), abs(signed))
                    realized = ((fill - old_avg) if old_q > 0 else (old_avg - fill)) * closed * mult
                    if abs(new_q) < 1e-9:
                        self.conn.execute("DELETE FROM positions WHERE account_id=? AND symbol=?", (bot_id, symbol))
                    else:
                        new_avg = old_avg if old_q * new_q > 0 else fill
                        self.conn.execute("UPDATE positions SET quantity=?, avg_price=?, current_price=? WHERE account_id=? AND symbol=?", (new_q, round(new_avg, 4), fill, bot_id, symbol))
            self.conn.execute("UPDATE accounts SET cash=cash+?, realized_pnl=realized_pnl+? WHERE account_id=?", (round(cash_delta, 4), round(realized, 4), bot_id))
            self.conn.execute("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'filled', ?)", (oid, bot_id, ts, symbol, asset_type, side, qty, fill, round(realized, 2), reason))

        order = {"order_id": oid, "symbol": symbol, "asset_type": asset_type, "side": side, "quantity": qty, "filled_price": fill, "realized_pnl": round(realized, 2), "reason": reason}
        mcp.maybe_mirror_order(bot_id, order, is_closing=is_closing)
        return order

    def mark(self, bot_id: str, spots: dict[str, float], vols: dict[str, float], as_of: date, mcp: RobinhoodMCPAdapter) -> None:
        for p in self.positions(bot_id):
            if p["asset_type"] == "stock":
                px = spots.get(p["symbol"])
                if px:
                    with self.conn:
                        self.conn.execute("UPDATE positions SET current_price=? WHERE account_id=? AND symbol=?", (round(px, 4), bot_id, p["symbol"]))
            else:
                spot = spots.get(p["underlying"])
                if not spot or not p["expiration"]:
                    continue
                dte = (date.fromisoformat(p["expiration"]) - as_of).days
                if dte <= 0:
                    intr = max(0.0, spot - p["strike"]) if p["option_type"] == "call" else max(0.0, p["strike"] - spot)
                    self.submit(bot_id, p["symbol"], "option", "sell" if p["quantity"] > 0 else "buy", abs(p["quantity"]), intr, "Option expiration settlement", mcp, p["underlying"], p["option_type"], p["strike"], p["expiration"])
                else:
                    theo, _ = black_scholes(spot, p["strike"], dte / 365.0, 0.042, vols.get(p["underlying"], 0.30), p["option_type"])
                    with self.conn:
                        self.conn.execute("UPDATE positions SET current_price=? WHERE account_id=? AND symbol=?", (round(theo, 4), bot_id, p["symbol"]))


def run_cycle(db: CloudPaperDB, feed: CloudMarketFeed, mcp: RobinhoodMCPAdapter, use_yahoo: bool = False, long_only_mcp: bool = False) -> None:
    feed.advance(WATCHLIST, use_yahoo=use_yahoo)
    as_of = datetime.now(timezone.utc).date()
    spots = {s: feed.last(s) for s in WATCHLIST}
    bars_map = {s: feed.bars(s) for s in WATCHLIST}
    vols = {s: calc_vol([b[4] for b in bars_map[s]]) for s in WATCHLIST}

    equities = {}
    for spec in BOT_SPECS:
        bid, strat = spec["bot_id"], spec["strategy"]
        db.mark(bid, spots, vols, as_of, mcp)
        for p in db.positions(bid):
            pnl_pct = ((p["current_price"] - p["avg_price"]) * (1 if p["quantity"] > 0 else -1)) / max(0.01, p["avg_price"])
            dte = (date.fromisoformat(p["expiration"]) - as_of).days if p["expiration"] else 999
            reason = ""
            if p["asset_type"] == "option":
                if dte <= 5:
                    reason = f"Option 5-DTE exit ({dte}d)"
                elif pnl_pct <= -spec["sl_opt"]:
                    reason = f"Option stop-loss ({pnl_pct * 100:.1f}%)"
                elif pnl_pct >= spec["tp_opt"]:
                    reason = f"Option take-profit (+{pnl_pct * 100:.1f}%)"
            else:
                if pnl_pct <= -spec["sl_stock"]:
                    reason = f"Stock stop-loss ({pnl_pct * 100:.1f}%)"
                elif pnl_pct >= spec["tp_stock"]:
                    reason = f"Stock take-profit (+{pnl_pct * 100:.1f}%)"
            if reason:
                db.submit(bid, p["symbol"], p["asset_type"], "sell" if p["quantity"] > 0 else "buy", abs(p["quantity"]), p["current_price"], reason, mcp, p["underlying"], p["option_type"], p["strike"], p["expiration"])

        for sym in WATCHLIST:
            acct = db.summary(bid)
            pos = acct["positions"]
            closes = [b[4] for b in bars_map[sym]]
            fast = calc_ema(closes, 5 if strat == "day_momentum" else 8)
            slow = calc_ema(closes, 13 if strat == "day_momentum" else 21)
            cur_rsi = calc_rsi(closes, 7 if strat == "day_momentum" else 14)
            bb_low, bb_mid, bb_high = calc_bb(closes, 20)
            spot, vol = spots[sym], vols[sym]
            stock_p = next((p for p in pos if p["symbol"] == sym and p["asset_type"] == "stock"), None)
            opt_p = next((p for p in pos if p["underlying"] == sym and p["asset_type"] == "option"), None)

            def buy_stock(why: str) -> None:
                if len(pos) < 6:
                    sh = int(min(acct["equity"] * 0.18, acct["buying_power"] * 0.9) // spot)
                    if sh >= 1:
                        db.submit(bid, sym, "stock", "buy", sh, spot, why, mcp)

            def trade_opt(opt_type: str, side: str, delta: float, why: str, dte: int = 30) -> None:
                if side == "sell" and (long_only_mcp or mcp.is_live_armed):
                    return
                if len(pos) >= 6:
                    return
                c = pick_option(build_option_chain(sym, spot, as_of, vol, dte), opt_type, delta)
                if not c:
                    return
                if side == "buy":
                    opt_mv = sum(max(0.0, p["quantity"] * p["current_price"] * 100) for p in pos if p["asset_type"] == "option")
                    budget = min(acct["equity"] * 0.14, max(0.0, acct["equity"] * 0.45 - opt_mv), acct["buying_power"] * 0.9)
                    qty = int(budget // (c["ask"] * 100))
                    if qty >= 1:
                        db.submit(bid, c["symbol"], "option", "buy", qty, c["ask"], f"{why} (delta={c['delta']:+.2f})", mcp, sym, opt_type, c["strike"], c["expiration"])
                else:
                    db.submit(bid, c["symbol"], "option", "sell", 1, c["bid"], f"{why} (delta={c['delta']:+.2f})", mcp, sym, opt_type, c["strike"], c["expiration"])

            if strat == "day_momentum":
                if stock_p:
                    if closes[-1] < fast[-1] * 0.995 or fast[-1] < slow[-1] or cur_rsi >= 80:
                        db.submit(bid, sym, "stock", "sell", stock_p["quantity"], spot, f"Day-trade exit (RSI7={cur_rsi:.1f})", mcp)
                elif fast[-1] > slow[-1] and closes[-1] > fast[-1] and 50 <= cur_rsi <= 74:
                    buy_stock(f"Day-trade momentum breakout (EMA5>13, RSI7={cur_rsi:.1f})")
            elif strat == "any_options":
                if opt_p and opt_p["quantity"] > 0 and ((opt_p["option_type"] == "call" and fast[-1] < slow[-1] * 0.992) or (opt_p["option_type"] == "put" and fast[-1] > slow[-1] * 1.008)):
                    db.submit(bid, opt_p["symbol"], "option", "sell", opt_p["quantity"], opt_p["current_price"], f"Momentum reversed (RSI={cur_rsi:.1f})", mcp, sym, opt_p["option_type"], opt_p["strike"], opt_p["expiration"])
                elif not opt_p:
                    if closes[-1] <= bb_low * 1.01 and cur_rsi <= 34 and spot <= 85:
                        trade_opt("put", "sell", 0.28, f"All-options oversold CSP (RSI={cur_rsi:.1f})")
                    elif fast[-1] > slow[-1] and closes[-1] > bb_mid and 53 <= cur_rsi <= 70:
                        trade_opt("call", "buy", 0.45, f"All-options bullish call (RSI={cur_rsi:.1f})")
                    elif fast[-1] < slow[-1] and closes[-1] < bb_mid and 30 <= cur_rsi <= 46:
                        trade_opt("put", "buy", 0.45, f"All-options bearish put (RSI={cur_rsi:.1f})")
            elif strat == "bullish_options":
                if opt_p and opt_p["quantity"] > 0 and opt_p["option_type"] == "call" and (fast[-1] < slow[-1] * 0.99 or cur_rsi >= 78):
                    db.submit(bid, opt_p["symbol"], "option", "sell", opt_p["quantity"], opt_p["current_price"], f"Close bullish call (RSI={cur_rsi:.1f})", mcp, sym, "call", opt_p["strike"], opt_p["expiration"])
                elif not opt_p:
                    if fast[-1] > slow[-1] and closes[-1] > bb_mid and 50 <= cur_rsi <= 68:
                        trade_opt("call", "buy", 0.50, f"Bullish breakout call (RSI={cur_rsi:.1f})", dte=35)
                    elif cur_rsi <= 40 and spot <= 85:
                        trade_opt("put", "sell", 0.28, f"Bullish pullback CSP (RSI={cur_rsi:.1f})")
            elif strat == "bearish_options":
                if opt_p and opt_p["quantity"] > 0 and opt_p["option_type"] == "put" and (fast[-1] > slow[-1] * 1.01 or cur_rsi <= 26):
                    db.submit(bid, opt_p["symbol"], "option", "sell", opt_p["quantity"], opt_p["current_price"], f"Close bearish put (RSI={cur_rsi:.1f})", mcp, sym, "put", opt_p["strike"], opt_p["expiration"])
                elif not opt_p:
                    if fast[-1] < slow[-1] and closes[-1] < bb_mid and 32 <= cur_rsi <= 48:
                        trade_opt("put", "buy", 0.48, f"Bearish breakdown put (RSI={cur_rsi:.1f})", dte=35)
                    elif closes[-1] >= bb_high and cur_rsi >= 72:
                        trade_opt("put", "buy", 0.40, f"Bearish overbought fade put (RSI={cur_rsi:.1f})")
            elif strat == "omni":
                if opt_p and opt_p["quantity"] > 0 and ((opt_p["option_type"] == "call" and fast[-1] < slow[-1]) or (opt_p["option_type"] == "put" and fast[-1] > slow[-1])):
                    db.submit(bid, opt_p["symbol"], "option", "sell", opt_p["quantity"], opt_p["current_price"], f"Omni close option (RSI={cur_rsi:.1f})", mcp, sym, opt_p["option_type"], opt_p["strike"], opt_p["expiration"])
                elif stock_p:
                    if fast[-1] < slow[-1] * 0.992 and cur_rsi < 44:
                        db.submit(bid, sym, "stock", "sell", stock_p["quantity"], spot, f"Omni exit stock (RSI={cur_rsi:.1f})", mcp)
                    elif stock_p["quantity"] >= 100 and not opt_p and cur_rsi >= 55:
                        trade_opt("call", "sell", 0.25, f"Omni covered call ({int(stock_p['quantity'])} sh)")
                elif not opt_p:
                    if closes[-1] > bb_high * 0.995 and fast[-1] > slow[-1] and 58 <= cur_rsi <= 74:
                        trade_opt("call", "buy", 0.45, f"Omni breakout call (RSI={cur_rsi:.1f})")
                    elif fast[-1] > slow[-1] and closes[-1] > bb_mid and 48 <= cur_rsi < 62:
                        buy_stock(f"Omni core stock entry (RSI={cur_rsi:.1f})")
                    elif fast[-1] < slow[-1] and closes[-1] < bb_mid and 32 <= cur_rsi <= 45:
                        trade_opt("put", "buy", 0.45, f"Omni bearish put (RSI={cur_rsi:.1f})")
                    elif closes[-1] <= bb_low * 1.01 and cur_rsi <= 33 and spot <= 85:
                        trade_opt("put", "sell", 0.28, f"Omni oversold CSP (RSI={cur_rsi:.1f})")

        equities[bid] = db.summary(bid)["equity"]

    prev_cyc = db.conn.execute("SELECT COALESCE(MAX(cycle), 0) FROM history").fetchone()[0]
    with db.conn:
        db.conn.execute("INSERT INTO history (timestamp, cycle, equities_json) VALUES (?, ?, ?)", (datetime.now(timezone.utc).isoformat(), prev_cyc + 1, json.dumps(equities)))


def export_dashboard(db: CloudPaperDB, mcp: RobinhoodMCPAdapter, docs_dir: Path, status_md: Path) -> dict:
    bots, positions = [], []
    tot_eq = tot_cash = tot_start = tot_real = tot_unreal = 0.0
    for spec in BOT_SPECS:
        s = db.summary(spec["bot_id"])
        rows = db.conn.execute("SELECT realized_pnl FROM orders WHERE account_id=? AND status='filled'", (spec["bot_id"],)).fetchall()
        closed = [float(r[0]) for r in rows if abs(float(r[0])) > 1e-4]
        wins, losses = [p for p in closed if p > 0], [p for p in closed if p < 0]
        wr = round(100.0 * len(wins) / len(closed), 1) if closed else 0.0
        pf = round(sum(wins) / abs(sum(losses)), 2) if losses else (round(sum(wins), 2) if wins else 0.0)
        tot_eq += s["equity"]; tot_cash += s["cash"]; tot_start += s["starting_cash"]
        tot_real += s["realized_pnl"]; tot_unreal += s["unrealized_pnl"]
        bots.append({
            "bot_id": spec["bot_id"], "name": spec["name"], "strategy": spec["strategy"], "desc": spec["desc"],
            "mcp_ready": spec["mcp_ready"], "starting_cash": s["starting_cash"], "cash": s["cash"],
            "equity": s["equity"], "return_pct": s["return_pct"], "drawdown_pct": s["drawdown_pct"],
            "realized_pnl": s["realized_pnl"], "unrealized_pnl": s["unrealized_pnl"],
            "open_positions": len(s["positions"]), "total_fills": len(rows), "closed_trades": len(closed),
            "win_rate_pct": wr, "profit_factor": pf,
        })
        for p in s["positions"]:
            unreal = (p["current_price"] - p["avg_price"]) * p["quantity"] * p["multiplier"]
            basis = abs(p["quantity"] * p["avg_price"] * p["multiplier"])
            positions.append({"bot_id": spec["bot_id"], "bot_name": spec["name"], "symbol": p["symbol"], "asset_type": p["asset_type"], "quantity": p["quantity"], "avg": round(p["avg_price"], 2), "mark": round(p["current_price"], 2), "pnl": round(unreal, 2), "pnl_pct": round(100.0 * unreal / basis, 1) if basis > 0 else 0.0})

    names = {s["bot_id"]: s["name"] for s in BOT_SPECS}
    orders = [{**dict(r), "bot_id": r["account_id"], "bot_name": names.get(r["account_id"], r["account_id"])} for r in db.conn.execute("SELECT * FROM orders ORDER BY timestamp DESC LIMIT 120").fetchall()]
    history = [{"timestamp": r["timestamp"], "cycle": r["cycle"], "equities": json.loads(r["equities_json"])} for r in db.conn.execute("SELECT * FROM history ORDER BY id DESC LIMIT 200").fetchall()][::-1]

    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "broker_mode": "ROBINHOOD MCP LIVE" if mcp.is_live_armed else "24/7 PAPER MODE (MCP-READY)",
        "fleet": {
            "starting_cash": round(tot_start, 2), "equity": round(tot_eq, 2), "cash": round(tot_cash, 2),
            "return_pct": round(100.0 * (tot_eq - tot_start) / tot_start, 2) if tot_start > 0 else 0.0,
            "realized_pnl": round(tot_real, 2), "unrealized_pnl": round(tot_unreal, 2),
            "open_positions": len(positions), "total_cycles": history[-1]["cycle"] if history else 0,
        },
        "bots": sorted(bots, key=lambda b: b["return_pct"], reverse=True),
        "positions": positions,
        "orders": orders,
        "history": history,
    }
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "live_data.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    (docs_dir / "index.html").write_text(_render_html(payload), encoding="utf-8")
    status_md.write_text(_render_md(payload), encoding="utf-8")
    return payload


def _render_md(d: dict) -> str:
    fl = d["fleet"]
    lines = [
        "# 24/7 5-Bot Paper Trading Live Scoreboard", "",
        f"**Mode:** `{d['broker_mode']}` | **Updated:** `{d['updated_at'][:19].replace('T', ' ')} UTC`  ",
        f"**Fleet Equity:** `${fl['equity']:,.2f}` (`{fl['return_pct']:+.2f}%`) | **Cycles:** `{fl['total_cycles']}` | **Open Positions:** `{fl['open_positions']}`", "",
        "## 1-Week MCP Graduation Leaderboard ($10,000 Start Each)", "",
        "| Rank | Bot | Equity | Return | Drawdown | Fills | Win Rate | Profit Factor |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for i, b in enumerate(d["bots"], 1):
        lines.append(f"| #{i} | **{b['name']}** | ${b['equity']:,.2f} | {b['return_pct']:+.2f}% | {b['drawdown_pct']:.2f}% | {b['total_fills']} | {b['win_rate_pct']:.1f}% | {b['profit_factor']:.2f} |")
    lines.extend(["", "## Latest 20 Automated Trades", "", "| Time (UTC) | Bot | Side | Qty | Symbol | Fill | Realized | Reason |", "|---|---|---|---:|---|---:|---:|---|"])
    for o in d["orders"][:20]:
        rp = f"${o['realized_pnl']:+,.2f}" if abs(o["realized_pnl"]) > 0.001 else "—"
        lines.append(f"| `{o['timestamp'][:16].replace('T', ' ')}` | {o['bot_name']} | **{o['side'].upper()}** | {o['quantity']:.0f} | `{o['symbol']}` | ${o['filled_price']:.2f} | {rp} | {o['reason']} |")
    return "\n".join(lines) + "\n"


def _render_html(d: dict) -> str:
    emb = json.dumps(d).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"/><meta name="viewport" content="width=device-width,initial-scale=1.0"/>
<title>24/7 5-Bot Paper Trading Tracker</title>
<style>
:root{{--bg:#0a0e17;--card:#121826;--border:#233047;--text:#e6edf7;--muted:#8ea0b8;--accent:#3b82f6;--green:#22c55e;--red:#ef4444;--amber:#f59e0b;}}
*{{box-sizing:border-box;}}body{{margin:0;padding:18px;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:var(--bg);color:var(--text);}}
.wrap{{max-width:1200px;margin:0 auto;display:flex;flex-direction:column;gap:14px;}}.row{{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;}}
.card{{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:15px;}}.g4{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;}}
.g5{{display:grid;grid-template-columns:repeat(auto-fit,minmax(205px,1fr));gap:12px;}}.pill{{font-size:12px;font-weight:600;padding:4px 10px;border-radius:999px;background:rgba(34,197,94,.14);color:var(--green);border:1px solid rgba(34,197,94,.38);}}
.muted{{color:var(--muted);font-size:12px;}}.mono{{font-family:ui-monospace,Menlo,monospace;font-variant-numeric:tabular-nums;}}.kpi{{font-size:22px;font-weight:700;margin-top:4px;}}
.bot{{cursor:pointer;transition:border-color .15s;}}.bot:hover,.bot.active{{border-color:var(--accent);}}.tw{{overflow-x:auto;}}table{{width:100%;border-collapse:collapse;font-size:12.5px;}}
th,td{{padding:8px;border-bottom:1px solid rgba(35,48,71,.75);text-align:left;white-space:nowrap;}}th{{color:var(--muted);}}td.num,th.num{{text-align:right;}}td.wrap{{white-space:normal;min-width:210px;}}
.pos{{color:var(--green);}}.neg{{color:var(--red);}}.warn{{color:var(--amber);}}canvas{{width:100%;height:260px;display:block;}}
.btn{{background:#1b2538;color:var(--text);border:1px solid var(--border);padding:6px 11px;border-radius:8px;font-size:12px;font-weight:600;cursor:pointer;}}
</style></head><body><div class="wrap">
<header class="row" style="border-bottom:1px solid var(--border);padding-bottom:12px;">
  <div><div class="row" style="justify-content:flex-start;gap:10px;"><h1 style="margin:0;font-size:20px;">24/7 5-Bot Paper Trading Live Tracker</h1><span id="mode-pill" class="pill"></span></div>
  <div id="sub" class="muted" style="margin-top:4px;"></div></div>
  <div class="row"><button id="b-all" class="btn">All 5 Bots</button><button id="b-ref" class="btn">Refresh</button></div>
</header>
<section class="g4">
  <div class="card"><div class="muted">Fleet Total Equity ($10k × 5)</div><div id="k-eq" class="kpi mono"></div><div id="k-ret" class="muted mono"></div></div>
  <div class="card"><div class="muted">Available Cash</div><div id="k-cash" class="kpi mono"></div><div id="k-cyc" class="muted mono"></div></div>
  <div class="card"><div class="muted">Unrealized P&amp;L</div><div id="k-un" class="kpi mono"></div><div id="k-op" class="muted"></div></div>
  <div class="card"><div class="muted">Realized P&amp;L</div><div id="k-re" class="kpi mono"></div><div id="k-ord" class="muted"></div></div>
</section>
<section id="bots" class="g5"></section>
<section class="card"><div class="row" style="margin-bottom:8px;"><strong style="font-size:14px;">Live Equity History (24/7 Cloud Runs)</strong><div id="leg" class="row muted" style="gap:10px;"></div></div><canvas id="cv"></canvas></section>
<section class="card"><div class="row" style="margin-bottom:8px;"><strong id="ph" style="font-size:14px;">Open Positions</strong><span id="pc" class="muted mono"></span></div><div class="tw"><table><thead><tr><th>Bot</th><th>Symbol</th><th>Type</th><th class="num">Qty</th><th class="num">Avg</th><th class="num">Mark</th><th class="num">P&amp;L</th></tr></thead><tbody id="pb"></tbody></table></div></section>
<section class="card"><div class="row" style="margin-bottom:8px;"><strong id="oh" style="font-size:14px;">Live Trade Feed</strong><span id="oc" class="muted mono"></span></div><div class="tw"><table><thead><tr><th>Time (UTC)</th><th>Bot</th><th>Side</th><th class="num">Qty</th><th>Symbol</th><th class="num">Fill</th><th class="num">Realized</th><th>Why the Bot Traded</th></tr></thead><tbody id="ob"></tbody></table></div></section>
</div><script>
const COLS={{"bot-day-momentum":"#f59e0b","bot-any-options":"#3b82f6","bot-bullish-options":"#22c55e","bot-bearish-options":"#ef4444","bot-omni":"#a855f7"}};
let d={emb}, sel=null;
const fU=v=>(v<0?"-":"")+"$"+Math.abs(v).toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}});
const fS=v=>(v>=0?"+":"-")+"$"+Math.abs(v).toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}});
function render(){{
  const f=d.fleet;
  document.getElementById("mode-pill").textContent=d.broker_mode;
  document.getElementById("sub").textContent="Last updated: "+d.updated_at.replace("T"," ").slice(0,19)+" UTC • Auto-refreshes every 60s • Click any bot card to filter";
  document.getElementById("k-eq").textContent=fU(f.equity);
  const kr=document.getElementById("k-ret"); kr.textContent=(f.return_pct>=0?"+":"")+f.return_pct.toFixed(2)+"% vs $"+f.starting_cash.toLocaleString(); kr.className="mono "+(f.return_pct>=0?"pos":"neg");
  document.getElementById("k-cash").textContent=fU(f.cash); document.getElementById("k-cyc").textContent=f.total_cycles+" automated cycles";
  const ku=document.getElementById("k-un"); ku.textContent=fS(f.unrealized_pnl); ku.className="kpi mono "+(f.unrealized_pnl>=0?"pos":"neg"); document.getElementById("k-op").textContent=f.open_positions+" open positions";
  const kre=document.getElementById("k-re"); kre.textContent=fS(f.realized_pnl); kre.className="kpi mono "+(f.realized_pnl>=0?"pos":"neg"); document.getElementById("k-ord").textContent=d.orders.length+" recent fills";
  document.getElementById("bots").innerHTML=d.bots.map((b,i)=>`<div class="card bot ${{sel===b.bot_id?"active":""}}" onclick="pick('${{b.bot_id}}')"><div class="row" style="gap:6px;"><strong style="font-size:13px;">#${{i+1}} ${{b.name}}</strong><span style="width:10px;height:10px;border-radius:50%;background:${{COLS[b.bot_id]}};display:inline-block;"></span></div><div class="muted">Win ${{b.win_rate_pct}}% • PF ${{b.profit_factor}} • DD ${{b.drawdown_pct}}%</div><div class="mono" style="font-size:19px;font-weight:700;margin-top:6px;">${{fU(b.equity)}}</div><div class="row mono" style="font-size:12px;margin-top:3px;"><span class="${{b.return_pct>=0?"pos":"neg"}}">${{b.return_pct>=0?"+":""}}${{b.return_pct.toFixed(2)}}%</span><span class="muted">${{b.open_positions}} open • ${{b.total_fills}} fills</span></div></div>`).join("");
  const lbl=sel?(d.bots.find(b=>b.bot_id===sel)?.name||sel):"All 5 Bots";
  const ps=sel?d.positions.filter(p=>p.bot_id===sel):d.positions;
  document.getElementById("ph").textContent="Open Positions — "+lbl; document.getElementById("pc").textContent=ps.length+" open";
  document.getElementById("pb").innerHTML=ps.length?ps.map(p=>`<tr><td>${{p.bot_name}}</td><td class="mono" style="font-weight:600;">${{p.symbol}}</td><td class="muted">${{p.asset_type.toUpperCase()}}</td><td class="num mono">${{p.quantity}}</td><td class="num mono">${{fU(p.avg)}}</td><td class="num mono">${{fU(p.mark)}}</td><td class="num mono ${{p.pnl>=0?"pos":"neg"}}">${{fS(p.pnl)}} (${{p.pnl_pct>=0?"+":""}}${{p.pnl_pct}}%)</td></tr>`).join(""):'<tr><td colspan="7" class="muted" style="text-align:center;padding:16px;">No open positions.</td></tr>';
  const os=sel?d.orders.filter(o=>o.bot_id===sel):d.orders;
  document.getElementById("oh").textContent="Live Trade Feed — "+lbl; document.getElementById("oc").textContent=os.length+" fills";
  document.getElementById("ob").innerHTML=os.length?os.slice(0,80).map(o=>`<tr><td class="mono muted">${{o.timestamp.replace("T"," ").slice(0,16)}}</td><td>${{o.bot_name}}</td><td class="mono ${{o.side==="buy"?"pos":"warn"}}" style="font-weight:700;">${{o.side.toUpperCase()}}</td><td class="num mono">${{o.quantity}}</td><td class="mono">${{o.symbol}}</td><td class="num mono">${{fU(o.filled_price)}}</td><td class="num mono ${{o.realized_pnl>0?"pos":(o.realized_pnl<0?"neg":"muted")}}">${{Math.abs(o.realized_pnl)>0.001?fS(o.realized_pnl):"—"}}</td><td class="wrap muted">${{o.reason}}</td></tr>`).join(""):'<tr><td colspan="8" class="muted" style="text-align:center;padding:16px;">No trades yet.</td></tr>';
  draw();
}}
function draw(){{
  document.getElementById("leg").innerHTML=d.bots.map(b=>`<span style="display:inline-flex;align-items:center;gap:4px;"><span style="width:9px;height:3px;background:${{COLS[b.bot_id]}};display:inline-block;"></span>${{b.name.replace(" Bot","")}}</span>`).join("");
  const cv=document.getElementById("cv"), dpr=window.devicePixelRatio||1, w=Math.max(420,cv.clientWidth||760), h=260;
  cv.width=w*dpr; cv.height=h*dpr; const ctx=cv.getContext("2d"); ctx.scale(dpr,dpr); ctx.clearRect(0,0,w,h);
  const hs=d.history.length>=2?d.history:[{{equities:Object.fromEntries(d.bots.map(b=>[b.bot_id,b.starting_cash]))}},{{equities:Object.fromEntries(d.bots.map(b=>[b.bot_id,b.equity]))}}];
  const vals=hs.flatMap(p=>Object.values(p.equities)), mn=Math.min(...vals,9800)*0.99, mx=Math.max(...vals,10200)*1.01;
  const pad={{t:14,r:14,b:22,l:66}}, pw=w-pad.l-pad.r, ph=h-pad.t-pad.b;
  const xOf=i=>pad.l+(i/Math.max(1,hs.length-1))*pw, yOf=v=>pad.t+((mx-v)/Math.max(1,mx-mn))*ph;
  ctx.font="12px ui-monospace,monospace"; ctx.strokeStyle="#233047"; ctx.fillStyle="#8ea0b8";
  for(let i=0;i<=4;i++){{const v=mn+((mx-mn)*i)/4, y=yOf(v); ctx.beginPath(); ctx.moveTo(pad.l,y); ctx.lineTo(w-pad.r,y); ctx.stroke(); ctx.textAlign="right"; ctx.fillText("$"+Math.round(v).toLocaleString(),pad.l-8,y+4);}}
  for(const b of d.bots){{ctx.strokeStyle=COLS[b.bot_id]; ctx.lineWidth=(!sel||sel===b.bot_id)?2.5:1; ctx.globalAlpha=(!sel||sel===b.bot_id)?1:.25; ctx.beginPath(); hs.forEach((p,i)=>{{const v=p.equities[b.bot_id]??b.starting_cash; i?ctx.lineTo(xOf(i),yOf(v)):ctx.moveTo(xOf(i),yOf(v));}}); ctx.stroke();}}
  ctx.globalAlpha=1;
}}
window.pick=id=>{{sel=sel===id?null:id; render();}};
document.getElementById("b-all").onclick=()=>{{sel=null; render();}};
async function refresh(){{try{{const r=await fetch("./live_data.json?t="+Date.now(),{{cache:"no-store"}}); if(r.ok){{d=await r.json(); render();}}}}catch(e){{}}}}
document.getElementById("b-ref").onclick=refresh; window.addEventListener("resize",draw); render(); setInterval(refresh,60000);
</script></body></html>"""


def main() -> None:
    parser = argparse.ArgumentParser(description="24/7 Cloud 5-Bot Paper Fleet + Robinhood MCP Bridge")
    parser.add_argument("--cycles", type=int, default=3)
    parser.add_argument("--cash", type=float, default=10_000.0)
    parser.add_argument("--use-yahoo", action="store_true")
    parser.add_argument("--mcp-long-only", action="store_true")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent
    db = CloudPaperDB(root / "data" / "paper_trader.db", starting_cash=args.cash)
    feed = CloudMarketFeed(root / "data" / "sim_market.json")
    mcp = RobinhoodMCPAdapter(root / "logs" / "mcp_audit.jsonl")
    use_yahoo = args.use_yahoo or mcp.is_live_armed
    long_only = args.mcp_long_only or mcp.is_live_armed
    cycles = 1 if use_yahoo else max(1, args.cycles)

    try:
        for _ in range(cycles):
            run_cycle(db, feed, mcp, use_yahoo=use_yahoo, long_only_mcp=long_only)
        payload = export_dashboard(db, mcp, root / "docs", root / "LIVE_STATUS.md")
        fl = payload["fleet"]
        print(f"[{payload['broker_mode']}] Cycle #{fl['total_cycles']} | Fleet Equity=${fl['equity']:,.2f} ({fl['return_pct']:+.2f}%) | Open={fl['open_positions']}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
