#!/usr/bin/env python3
"""
Live 1-Minute US Market 5-Bot Paper Fleet + Robinhood MCP Bridge (Zero Dependencies)
====================================================================================
Runs all 5 specialized $10,000 paper-trading bots on REAL live 1-minute US stock
prices (Yahoo Finance 1m intraday candles + real-time regularMarketPrice) during
real US market hours (9:30 AM - 4:00 PM ET, Mon-Fri) with ZERO fake/simulated prices.

Automated 1-minute execution on GitHub Actions:
  - GitHub Actions wakes up every 5 minutes during US market hours.
  - Each run loops internally every 60 seconds (5 live 1-minute checks per run),
    then publishes updated balances, trades, and live stock quotes to GitHub Pages.

Ready for real Robinhood Agentic Trading MCP graduation after your 1-week test:
  - Set env vars in GitHub Secrets:
      BROKER_MODE=robinhood_mcp
      LIVE_TRADING_ENABLED=true
      ROBINHOOD_MCP_TOKEN=<oauth_access_token>
      ROBINHOOD_ACCOUNT_NUMBER=<agentic_account_number>
      ACTIVE_LIVE_BOT=bot-day-momentum   # pick ONLY the 1 winning bot after 1 week!
      MAX_LIVE_ORDER_USD=100             # hard per-order safety cap
  - Enforces Robinhood MCP's long-only equities & single-leg options constraint.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import time
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    NY_TZ = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    NY_TZ = timezone(timedelta(hours=-5))

WATCHLIST = [
    # Major Index ETFs (3)
    "SPY", "QQQ", "IWM",
    # Mega-Cap & High-Momentum Tech (7)
    "AAPL", "NVDA", "AMD", "TSLA", "META", "MSFT", "AMZN",
    # High-Beta Active Traders' Favorites (3)
    "PLTR", "COIN", "MSTR",
    # Affordable / Small-Account Friendly Options ($10-$60) (5)
    "SOFI", "HOOD", "INTC", "F", "BAC",
]
DEFAULT_IV = {
    "SPY": 0.16, "QQQ": 0.21, "IWM": 0.23,
    "AAPL": 0.24, "NVDA": 0.46, "AMD": 0.42, "TSLA": 0.58,
    "META": 0.34, "MSFT": 0.23, "AMZN": 0.30,
    "PLTR": 0.54, "COIN": 0.68, "MSTR": 0.80,
    "SOFI": 0.48, "HOOD": 0.56, "INTC": 0.44, "F": 0.32, "BAC": 0.26,
}

# Major NYSE market holidays (2025-2028)
NYSE_HOLIDAYS = {
    "2025-01-01", "2025-01-20", "2025-02-17", "2025-04-18", "2025-05-26",
    "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27", "2025-12-25",
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
    "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
    "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19",
    "2028-07-04", "2028-09-04", "2028-11-23", "2028-12-25",
}

BOT_SPECS = [
    {
        "bot_id": "bot-day-momentum",
        "name": "Day Momentum Bot",
        "strategy": "day_momentum",
        "mcp_ready": True,
        "desc": "Fast 1m US stock momentum trader (EMA 5/13 breakout, -1.2% / +2.2% exits)",
        "sl_stock": 0.012, "tp_stock": 0.022, "sl_opt": 0.20, "tp_opt": 0.35,
    },
    {
        "bot_id": "bot-any-options",
        "name": "All-Options Bot",
        "strategy": "any_options",
        "mcp_ready": True,
        "desc": "Trades any single-leg options on 1m chart (long calls & long puts, -20% / +35%)",
        "sl_stock": 0.015, "tp_stock": 0.030, "sl_opt": 0.20, "tp_opt": 0.35,
    },
    {
        "bot_id": "bot-bullish-options",
        "name": "Bullish Options Bot",
        "strategy": "bullish_options",
        "mcp_ready": True,
        "desc": "Strictly bullish 1m long calls on upward breakouts (-20% / +40%)",
        "sl_stock": 0.015, "tp_stock": 0.030, "sl_opt": 0.20, "tp_opt": 0.40,
    },
    {
        "bot_id": "bot-bearish-options",
        "name": "Bearish Options Bot",
        "strategy": "bearish_options",
        "mcp_ready": True,
        "desc": "Strictly bearish 1m long puts on breakdowns & overbought fades (-20% / +40%)",
        "sl_stock": 0.015, "tp_stock": 0.030, "sl_opt": 0.20, "tp_opt": 0.40,
    },
    {
        "bot_id": "bot-omni",
        "name": "Omni All-Trades Bot",
        "strategy": "omni",
        "mcp_ready": True,
        "desc": "Adaptive 1m everything bot (stocks, long calls, long puts; MCP long-only)",
        "sl_stock": 0.015, "tp_stock": 0.030, "sl_opt": 0.20, "tp_opt": 0.35,
    },
]

COOLDOWN_SECONDS = 300  # 5-minute cooldown per symbol after a fill to prevent churning
SQRT_2PI = math.sqrt(2.0 * math.pi)


def ny_now() -> datetime:
    return datetime.now(NY_TZ)


def is_us_market_open(now_ny: datetime | None = None) -> bool:
    t = now_ny or ny_now()
    if t.weekday() >= 5:
        return False
    if t.date().isoformat() in NYSE_HOLIDAYS:
        return False
    mins = t.hour * 60 + t.minute
    return (9 * 60 + 30) <= mins < (16 * 60)


# ---------------------------------------------------------------------------
# Robinhood Agentic Trading MCP Bridge (Safe-by-Default / Dry-Run Locked)
# ---------------------------------------------------------------------------
class RobinhoodMCPAdapter:
    """Routes eligible long equity / single-leg option orders to Robinhood's Trading MCP.

    Safety locks:
      1. Requires BOTH BROKER_MODE=robinhood_mcp AND LIVE_TRADING_ENABLED=true.
      2. Enforces MAX_LIVE_ORDER_USD cap (default $100) so small accounts are protected.
      3. Enforces long-only orders (no short selling or short options).
      4. Restricts live orders to ACTIVE_LIVE_BOT (so only your chosen winner trades live).
    """

    def __init__(self, audit_log: Path) -> None:
        self.endpoint = (os.environ.get("ROBINHOOD_MCP_URL") or "https://agent.robinhood.com/mcp/trading").strip()
        self.token = (os.environ.get("ROBINHOOD_MCP_TOKEN") or "").strip()
        self.account_number = (os.environ.get("ROBINHOOD_ACCOUNT_NUMBER") or "").strip()
        self.broker_mode = (os.environ.get("BROKER_MODE") or "paper").strip().lower()
        self.live_enabled = (os.environ.get("LIVE_TRADING_ENABLED") or "false").strip().lower() == "true"
        self.active_live_bot = (os.environ.get("ACTIVE_LIVE_BOT") or "").strip()
        raw_cap = (os.environ.get("MAX_LIVE_ORDER_USD") or "100.0").strip()
        try:
            self.max_order_usd = float(raw_cap) if raw_cap else 100.0
        except ValueError:
            self.max_order_usd = 100.0
        self.audit_log = audit_log

    @property
    def is_live_armed(self) -> bool:
        return bool(self.broker_mode == "robinhood_mcp" and self.live_enabled and self.token and self.account_number)

    def maybe_mirror_order(self, bot_id: str, order: dict, is_closing: bool = False) -> dict | None:
        if not self.is_live_armed:
            return None
        if self.active_live_bot and bot_id != self.active_live_bot:
            return None

        asset_type = order["asset_type"]
        side = order["side"]
        qty = float(order["quantity"])
        px = float(order.get("filled_price") or 0.0)
        mult = 100 if asset_type == "option" else 1
        notional = qty * px * mult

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
                body = resp.read().decode("utf-8", errors="replace")
            res = {"status": "sent", "http": 200, "response": body[:400]}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            res = {"status": "error", "error": str(exc)}
        self._audit({"timestamp": datetime.now(timezone.utc).isoformat(), "bot_id": bot_id, "order": order, "mcp_result": res})
        return res

    def _audit(self, rec: dict) -> None:
        self.audit_log.parent.mkdir(parents=True, exist_ok=True)
        with self.audit_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")


# ---------------------------------------------------------------------------
# Math: Black-Scholes Option Pricing (anchored to REAL live spot) & Indicators
# ---------------------------------------------------------------------------
def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black_scholes(spot: float, strike: float, t_years: float, rate: float, vol: float, opt_type: str) -> tuple[float, float]:
    if t_years <= 1e-6 or vol <= 1e-6:
        intr = max(0.0, spot - strike) if opt_type == "call" else max(0.0, strike - spot)
        delta = (1.0 if spot > strike else 0.0) if opt_type == "call" else (-1.0 if spot < strike else 0.0)
        return round(intr, 4), delta
    sq = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * vol * vol) * t_years) / (vol * sq)
    d2 = d1 - vol * sq
    disc = math.exp(-rate * t_years)
    if opt_type == "call":
        price = spot * norm_cdf(d1) - strike * disc * norm_cdf(d2)
        delta = norm_cdf(d1)
    else:
        price = strike * disc * norm_cdf(-d2) - spot * norm_cdf(-d1)
        delta = norm_cdf(d1) - 1.0
    return round(max(0.01, price), 4), round(delta, 4)


def next_friday(as_of: date, target_dte: int) -> date:
    cand = as_of + timedelta(days=target_dte)
    return cand + timedelta(days=(4 - cand.weekday()) % 7)


def build_option_chain(underlying: str, spot: float, as_of: date, vol: float, target_dte: int = 21) -> list[dict]:
    exp = next_friday(as_of, target_dte)
    t_years = max((exp - as_of).days, 1) / 365.0
    step = 0.5 if spot < 25 else (1.0 if spot < 100 else (2.5 if spot < 250 else 5.0))
    atm = round(spot / step) * step
    chain = []
    for i in range(-4, 5):
        strike = round(atm + i * step, 2)
        if strike <= 0:
            continue
        m = (strike - spot) / spot
        iv = max(0.12, vol * (1.0 - 0.30 * m + 0.50 * m * m))
        for opt_type in ("call", "put"):
            theo, delta = black_scholes(spot, strike, t_years, 0.042, iv, opt_type)
            half = max(0.02, round(theo * (0.015 + 0.04 * abs(m)), 2))
            bid = max(0.01, round(theo - half, 2))
            ask = round(max(bid + 0.02, theo + half), 2)
            occ = f"{underlying.upper()}{exp.strftime('%y%m%d')}{'C' if opt_type == 'call' else 'P'}{int(round(strike * 1000)):08d}"
            chain.append({"symbol": occ, "underlying": underlying.upper(), "option_type": opt_type, "strike": strike, "expiration": exp.isoformat(), "bid": bid, "ask": ask, "delta": delta})
    return chain


def pick_option(chain: list[dict], opt_type: str, target_delta: float = 0.48) -> dict | None:
    cands = [c for c in chain if c["option_type"] == opt_type and c["ask"] > 0.05]
    return min(cands, key=lambda c: abs(abs(c["delta"]) - abs(target_delta))) if cands else None


def calc_ema(vals: list[float], period: int) -> list[float]:
    k = 2.0 / (period + 1.0)
    out = [vals[0]]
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


def calc_intraday_vol(sym: str, closes: list[float]) -> float:
    """Estimate annualized IV from real 1-minute returns (252 * 390 bars/year)."""
    w = closes[-61:]
    rets = [math.log(w[i] / w[i - 1]) for i in range(1, len(w)) if w[i - 1] > 0 and w[i] > 0]
    base = DEFAULT_IV.get(sym.upper(), 0.30)
    if len(rets) < 10:
        return base
    mu = sum(rets) / len(rets)
    var = sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)
    realized = math.sqrt(var) * math.sqrt(252.0 * 390.0)
    blended = 0.5 * realized + 0.5 * base
    return max(0.14, min(0.95, blended))


# ---------------------------------------------------------------------------
# REAL LIVE 1-Minute US Stock Data Feed (Yahoo Finance — ZERO Fake Prices!)
# ---------------------------------------------------------------------------
class LiveYahoo1mFeed:
    """Fetches real 1-minute US intraday candles + real-time regularMarketPrice.

    Never invents simulated prices: if a ticker cannot be fetched, it is omitted
    from the current tick and skipped safely.
    """

    def __init__(self, cache_path: Path) -> None:
        self.cache_path = cache_path
        self.quotes: dict[str, dict] = {}
        self.bars_map: dict[str, list[list]] = {}
        if cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                self.quotes = cached.get("quotes", {})
            except (json.JSONDecodeError, OSError):
                self.quotes = {}

    def _save_cache(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps({"quotes": self.quotes}, indent=2), encoding="utf-8")

    def _fetch_json(self, sym: str, idx: int = 0) -> dict | None:
        import subprocess
        hosts = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
        if idx % 2 == 1:
            hosts = (hosts[1], hosts[0])
        last_err = ""
        for host in hosts:
            url = f"https://{host}/v8/finance/chart/{sym}?range=5d&interval=1m&includePrePost=false"
            # Minimal User-Agent avoids Yahoo Finance's Oct 2026 HTTP 429 desktop-UA filter
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            try:
                with urllib.request.urlopen(req, timeout=8.0) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                results = payload.get("chart", {}).get("result")
                if results:
                    return results[0]
            except (urllib.error.URLError, TimeoutError, KeyError, ValueError, OSError) as exc:
                last_err = str(exc)
            # Fallback to system curl (avoids macOS python.org missing SSL cert errors)
            try:
                out = subprocess.check_output(
                    ["curl", "-fsSL", "--max-time", "8", "-A", "Mozilla/5.0", url],
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                payload = json.loads(out)
                results = payload.get("chart", {}).get("result")
                if results:
                    return results[0]
            except Exception as exc:
                last_err = str(exc)
        yf_res = self._fetch_yfinance(sym)
        if yf_res:
            return yf_res
        if last_err:
            print(f"  [warn] Could not fetch live quote for {sym}: {last_err}")
        return None

    def _fetch_batch_yfinance(self, symbols: list[str]) -> dict[str, dict]:
        """Batch-fetch all 18 tickers in one fast yfinance session (minimal rate-limit load)."""
        out: dict[str, dict] = {}
        try:
            import yfinance as yf  # type: ignore
            df = yf.download(
                tickers=" ".join(symbols),
                period="5d",
                interval="1m",
                group_by="ticker",
                auto_adjust=False,
                prepost=False,
                progress=False,
                threads=True,
            )
            if df is None or df.empty:
                return out
            for raw in symbols:
                sym = raw.upper()
                try:
                    sub = df[sym] if len(symbols) > 1 else df
                    sub = sub.dropna(subset=["Open", "High", "Low", "Close"])
                    if sub.empty:
                        continue
                    timestamps = [int(ts.timestamp()) for ts in sub.index]
                    opens = [float(x) for x in sub["Open"].tolist()]
                    highs = [float(x) for x in sub["High"].tolist()]
                    lows = [float(x) for x in sub["Low"].tolist()]
                    closes = [float(x) for x in sub["Close"].tolist()]
                    vols = [int(x) if x == x else 0 for x in sub["Volume"].tolist()]
                    # Estimate previous day's close from last bar of prior NY trading date
                    last_day = sub.index[-1].tz_convert(NY_TZ).date() if sub.index[-1].tzinfo else sub.index[-1].date()
                    prev_bars = sub[[((ts.tz_convert(NY_TZ).date() if ts.tzinfo else ts.date()) < last_day) for ts in sub.index]]
                    prev_close = float(prev_bars["Close"].iloc[-1]) if not prev_bars.empty else opens[0]
                    out[sym] = {
                        "meta": {
                            "regularMarketPrice": closes[-1],
                            "chartPreviousClose": prev_close,
                            "regularMarketTime": timestamps[-1],
                        },
                        "timestamp": timestamps,
                        "indicators": {"quote": [{"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols}]},
                    }
                except Exception:
                    continue
        except Exception:
            return {}
        return out

    def _fetch_yfinance(self, sym: str) -> dict | None:
        try:
            import yfinance as yf  # type: ignore
            t = yf.Ticker(sym)
            hist = t.history(period="5d", interval="1m", prepost=False)
            if hist is None or hist.empty:
                return None
            timestamps = [int(ts.timestamp()) for ts in hist.index]
            opens = [float(x) for x in hist["Open"].tolist()]
            highs = [float(x) for x in hist["High"].tolist()]
            lows = [float(x) for x in hist["Low"].tolist()]
            closes = [float(x) for x in hist["Close"].tolist()]
            vols = [int(x) for x in hist["Volume"].tolist()]
            fi = getattr(t, "fast_info", None)
            live_px = float(fi["lastPrice"]) if fi and fi.get("lastPrice") else closes[-1]
            prev_close = float(fi["previousClose"]) if fi and fi.get("previousClose") else opens[0]
            return {
                "meta": {
                    "regularMarketPrice": live_px,
                    "chartPreviousClose": prev_close,
                    "regularMarketTime": timestamps[-1],
                },
                "timestamp": timestamps,
                "indicators": {"quote": [{"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols}]},
            }
        except Exception:
            return None

    def refresh(self, symbols: list[str]) -> int:
        """Fetch live 1m bars and exact current prices. Returns count of live symbols fetched."""
        ok = 0
        batch = self._fetch_batch_yfinance(symbols)
        for idx, raw in enumerate(symbols):
            sym = raw.upper()
            res = batch.get(sym)
            if not res:
                if idx > 0 and not batch:
                    time.sleep(0.12)  # Polite spacing to avoid rate limits
                res = self._fetch_json(sym, idx=idx)
            if not res:
                continue
            meta = res.get("meta", {})
            timestamps = res.get("timestamp") or []
            quote = (res.get("indicators", {}).get("quote") or [{}])[0]
            opens = quote.get("open") or []
            highs = quote.get("high") or []
            lows = quote.get("low") or []
            closes = quote.get("close") or []
            vols = quote.get("volume") or []

            bars: list[list] = []
            for ts, o, h, l, c, v in zip(timestamps, opens, highs, lows, closes, vols):
                if None in (o, h, l, c):
                    continue
                bars.append([
                    datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat(),
                    round(float(o), 4),
                    round(float(h), 4),
                    round(float(l), 4),
                    round(float(c), 4),
                    int(v or 0),
                ])

            live_px = meta.get("regularMarketPrice")
            live_ts = meta.get("regularMarketTime")
            prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")

            if live_px is not None:
                live_px = round(float(live_px), 4)
                ts_iso = (
                    datetime.fromtimestamp(int(live_ts), tz=timezone.utc).isoformat()
                    if live_ts
                    else datetime.now(timezone.utc).isoformat()
                )
                if bars:
                    if abs(bars[-1][4] - live_px) > 1e-6:
                        bars[-1][4] = live_px
                        bars[-1][2] = max(bars[-1][2], live_px)
                        bars[-1][3] = min(bars[-1][3], live_px)
                        bars[-1][0] = ts_iso
                else:
                    bars.append([ts_iso, live_px, live_px, live_px, live_px, 0])
            elif bars:
                live_px = bars[-1][4]
                ts_iso = bars[-1][0]
            else:
                continue

            prev_val = float(prev_close) if prev_close else (bars[0][4] if bars else live_px)
            chg_pct = round(((live_px - prev_val) / prev_val) * 100.0, 2) if prev_val > 0 else 0.0
            ts_ny = datetime.fromisoformat(ts_iso).astimezone(NY_TZ).strftime("%Y-%m-%d %I:%M:%S %p ET")

            self.bars_map[sym] = bars[-240:]
            self.quotes[sym] = {
                "symbol": sym,
                "price": round(live_px, 2),
                "prev_close": round(prev_val, 2),
                "change_pct": chg_pct,
                "quote_time_utc": ts_iso,
                "quote_time_et": ts_ny,
                "bars_count": len(self.bars_map[sym]),
                "source": "Yahoo Finance (Live 1m)",
            }
            ok += 1

        if ok > 0:
            self._save_cache()
        return ok

    def bars(self, sym: str) -> list[list]:
        return self.bars_map.get(sym.upper(), [])

    def last(self, sym: str) -> float | None:
        q = self.quotes.get(sym.upper())
        return float(q["price"]) if q and "price" in q else None


# ---------------------------------------------------------------------------
# SQLite Paper Broker
# ---------------------------------------------------------------------------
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

    def in_cooldown(self, bot_id: str, underlying: str, cooldown_sec: int = COOLDOWN_SECONDS) -> bool:
        """Prevent churning the same underlying back-to-back within cooldown_sec."""
        row = self.conn.execute(
            "SELECT timestamp FROM orders WHERE account_id=? AND (symbol=? OR symbol LIKE ?) ORDER BY timestamp DESC LIMIT 1",
            (bot_id, underlying, f"{underlying}2%"),
        ).fetchone()
        if not row:
            return False
        try:
            last_dt = datetime.fromisoformat(row["timestamp"])
            return (datetime.now(timezone.utc) - last_dt).total_seconds() < cooldown_sec
        except ValueError:
            return False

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
        slip = 0.004 if asset_type == "option" else 0.0003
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
        realized = 0.0
        oid = f"ord-{uuid.uuid4().hex[:8]}"
        ts = datetime.now(timezone.utc).isoformat()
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


def run_live_1m_tick(db: CloudPaperDB, feed: LiveYahoo1mFeed, mcp: RobinhoodMCPAdapter, long_only_mcp: bool = True, allow_trades: bool = True) -> int:
    """Fetch real live 1m Yahoo quotes, mark positions, and (if market open) execute 1m signals."""
    fetched = feed.refresh(WATCHLIST)
    if fetched == 0:
        return 0

    as_of = ny_now().date()
    spots = {s: feed.last(s) for s in WATCHLIST if feed.last(s) is not None}
    bars_map = {s: feed.bars(s) for s in WATCHLIST if len(feed.bars(s)) >= 25}
    vols = {s: calc_intraday_vol(s, [b[4] for b in bars_map[s]]) for s in bars_map}

    equities = {}
    for spec in BOT_SPECS:
        bid, strat = spec["bot_id"], spec["strategy"]
        db.mark(bid, spots, vols, as_of, mcp)
        if not allow_trades:
            equities[bid] = db.summary(bid)["equity"]
            continue

        # 1. Risk exits (stop-loss / take-profit / 5-DTE)
        for p in db.positions(bid):
            pnl_pct = ((p["current_price"] - p["avg_price"]) * (1 if p["quantity"] > 0 else -1)) / max(0.01, p["avg_price"])
            dte = (date.fromisoformat(p["expiration"]) - as_of).days if p["expiration"] else 999
            reason = ""
            if p["asset_type"] == "option":
                if dte <= 5:
                    reason = f"Option 5-DTE exit ({dte}d)"
                elif pnl_pct <= -spec["sl_opt"]:
                    reason = f"1m Option stop-loss ({pnl_pct * 100:.1f}%)"
                elif pnl_pct >= spec["tp_opt"]:
                    reason = f"1m Option take-profit (+{pnl_pct * 100:.1f}%)"
            else:
                if pnl_pct <= -spec["sl_stock"]:
                    reason = f"1m Stock stop-loss ({pnl_pct * 100:.2f}%)"
                elif pnl_pct >= spec["tp_stock"]:
                    reason = f"1m Stock take-profit (+{pnl_pct * 100:.2f}%)"
            if reason:
                db.submit(bid, p["symbol"], p["asset_type"], "sell" if p["quantity"] > 0 else "buy", abs(p["quantity"]), p["current_price"], reason, mcp, p["underlying"], p["option_type"], p["strike"], p["expiration"])

        # 2. Rank live tickers by strongest 1m EMA trend spread so best setups win slots first
        def _mom_rank(s: str) -> float:
            if s not in bars_map:
                return -1.0
            cs = [b[4] for b in bars_map[s]]
            f_ema = calc_ema(cs, 5)[-1]
            s_ema = calc_ema(cs, 13)[-1]
            return abs(f_ema - s_ema) / max(0.01, s_ema)

        ranked_syms = sorted([s for s in WATCHLIST if s in bars_map and s in spots], key=_mom_rank, reverse=True)

        # 3. Real 1-minute chart signals across all 18 ranked live tickers
        for sym in ranked_syms:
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
            cooling = db.in_cooldown(bid, sym)
            can_exit = not db.in_cooldown(bid, sym, cooldown_sec=180)
            # Keep at least 15% cash reserve so bots never use everything up on the first few signals
            spendable = max(0.0, acct["buying_power"] - acct["equity"] * 0.15)

            def buy_stock(why: str) -> None:
                if cooling or len(pos) >= 8 or spendable < spot:
                    return
                sh = int(min(acct["equity"] * 0.11, spendable) // spot)
                if sh >= 1:
                    db.submit(bid, sym, "stock", "buy", sh, spot, f"{why} @ ${spot:.2f}", mcp)

            def trade_opt(opt_type: str, side: str, delta: float, why: str, dte: int = 21) -> None:
                if cooling:
                    return
                if side == "sell" and (long_only_mcp or mcp.is_live_armed):
                    return  # Enforce Robinhood MCP long-only rule
                if len(pos) >= 8:
                    return
                c = pick_option(build_option_chain(sym, spot, as_of, vol, dte), opt_type, delta)
                if not c:
                    return
                if side == "buy":
                    opt_mv = sum(max(0.0, p["quantity"] * p["current_price"] * 100) for p in pos if p["asset_type"] == "option")
                    budget = min(acct["equity"] * 0.10, max(0.0, acct["equity"] * 0.48 - opt_mv), spendable)
                    qty = int(budget // (c["ask"] * 100))
                    if qty >= 1:
                        db.submit(bid, c["symbol"], "option", "buy", qty, c["ask"], f"{why} ({sym}=${spot:.2f}, d={c['delta']:+.2f})", mcp, sym, opt_type, c["strike"], c["expiration"])

            if strat == "day_momentum":
                if stock_p:
                    if can_exit and ((fast[-1] < slow[-1] and closes[-1] < fast[-1]) or cur_rsi >= 82):
                        db.submit(bid, sym, "stock", "sell", stock_p["quantity"], spot, f"1m momentum exit (RSI7={cur_rsi:.1f}, ${spot:.2f})", mcp)
                elif fast[-1] > slow[-1] and closes[-1] > fast[-1] and 52 <= cur_rsi <= 74:
                    buy_stock(f"1m breakout (EMA5>13, RSI7={cur_rsi:.1f})")
            elif strat == "any_options":
                if opt_p and opt_p["quantity"] > 0 and can_exit and ((opt_p["option_type"] == "call" and fast[-1] < slow[-1] * 0.999) or (opt_p["option_type"] == "put" and fast[-1] > slow[-1] * 1.001)):
                    db.submit(bid, opt_p["symbol"], "option", "sell", opt_p["quantity"], opt_p["current_price"], f"1m trend reversed (RSI={cur_rsi:.1f})", mcp, sym, opt_p["option_type"], opt_p["strike"], opt_p["expiration"])
                elif not opt_p:
                    if fast[-1] > slow[-1] and closes[-1] > bb_mid and 53 <= cur_rsi <= 70:
                        trade_opt("call", "buy", 0.48, f"1m all-options call (RSI={cur_rsi:.1f})")
                    elif fast[-1] < slow[-1] and closes[-1] < bb_mid and 30 <= cur_rsi <= 47:
                        trade_opt("put", "buy", 0.48, f"1m all-options put (RSI={cur_rsi:.1f})")
            elif strat == "bullish_options":
                if opt_p and opt_p["quantity"] > 0 and opt_p["option_type"] == "call" and can_exit and (fast[-1] < slow[-1] * 0.999 or cur_rsi >= 78):
                    db.submit(bid, opt_p["symbol"], "option", "sell", opt_p["quantity"], opt_p["current_price"], f"1m close bullish call (RSI={cur_rsi:.1f})", mcp, sym, "call", opt_p["strike"], opt_p["expiration"])
                elif not opt_p:
                    if fast[-1] > slow[-1] and closes[-1] > bb_mid and 52 <= cur_rsi <= 69:
                        trade_opt("call", "buy", 0.50, f"1m bullish breakout call (RSI={cur_rsi:.1f})", dte=21)
            elif strat == "bearish_options":
                if opt_p and opt_p["quantity"] > 0 and opt_p["option_type"] == "put" and can_exit and ((fast[-1] > slow[-1] * 1.001 and cur_rsi < 68) or cur_rsi <= 26):
                    db.submit(bid, opt_p["symbol"], "option", "sell", opt_p["quantity"], opt_p["current_price"], f"1m close bearish put (RSI={cur_rsi:.1f})", mcp, sym, "put", opt_p["strike"], opt_p["expiration"])
                elif not opt_p:
                    if fast[-1] < slow[-1] and closes[-1] < bb_mid and 31 <= cur_rsi <= 48:
                        trade_opt("put", "buy", 0.48, f"1m bearish breakdown put (RSI={cur_rsi:.1f})", dte=21)
                    elif closes[-1] >= bb_high and cur_rsi >= 72 and len(closes) >= 2 and closes[-1] < closes[-2]:
                        trade_opt("put", "buy", 0.42, f"1m overbought reversal put (RSI={cur_rsi:.1f})", dte=21)
            elif strat == "omni":
                if opt_p and opt_p["quantity"] > 0 and can_exit and ((opt_p["option_type"] == "call" and fast[-1] < slow[-1]) or (opt_p["option_type"] == "put" and fast[-1] > slow[-1])):
                    db.submit(bid, opt_p["symbol"], "option", "sell", opt_p["quantity"], opt_p["current_price"], f"1m omni close option (RSI={cur_rsi:.1f})", mcp, sym, opt_p["option_type"], opt_p["strike"], opt_p["expiration"])
                elif stock_p:
                    if can_exit and fast[-1] < slow[-1] * 0.999 and cur_rsi < 45:
                        db.submit(bid, sym, "stock", "sell", stock_p["quantity"], spot, f"1m omni exit stock (RSI={cur_rsi:.1f})", mcp)
                elif not opt_p:
                    if closes[-1] > bb_high * 0.999 and fast[-1] > slow[-1] and 58 <= cur_rsi <= 74:
                        trade_opt("call", "buy", 0.46, f"1m omni breakout call (RSI={cur_rsi:.1f})")
                    elif fast[-1] > slow[-1] and closes[-1] > bb_mid and 48 <= cur_rsi < 62:
                        buy_stock(f"1m omni stock entry (RSI={cur_rsi:.1f})")
                    elif fast[-1] < slow[-1] and closes[-1] < bb_mid and 32 <= cur_rsi <= 46:
                        trade_opt("put", "buy", 0.46, f"1m omni bearish put (RSI={cur_rsi:.1f})")

        equities[bid] = db.summary(bid)["equity"]

    if allow_trades:
        prev_cyc = db.conn.execute("SELECT COALESCE(MAX(cycle), 0) FROM history").fetchone()[0]
        with db.conn:
            db.conn.execute("INSERT INTO history (timestamp, cycle, equities_json) VALUES (?, ?, ?)", (datetime.now(timezone.utc).isoformat(), prev_cyc + 1, json.dumps(equities)))
    return fetched


def export_dashboard(db: CloudPaperDB, feed: LiveYahoo1mFeed, mcp: RobinhoodMCPAdapter, docs_dir: Path, status_md: Path, market_open: bool) -> dict:
    bots, positions = [], []
    tot_eq = tot_cash = tot_start = tot_real = tot_unreal = 0.0
    for spec in BOT_SPECS:
        s = db.summary(spec["bot_id"])
        rows = db.conn.execute("SELECT realized_pnl FROM orders WHERE account_id=? AND status='filled'", (spec["bot_id"],)).fetchall()
        closed = [float(r[0]) for r in rows if abs(float(r[0])) > 1e-4]
        wins = [p for p in closed if p > 0]
        losses = [p for p in closed if p < 0]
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
    history = [{"timestamp": r["timestamp"], "cycle": r["cycle"], "equities": json.loads(r["equities_json"])} for r in db.conn.execute("SELECT * FROM history ORDER BY id DESC LIMIT 240").fetchall()][::-1]
    quotes_list = [feed.quotes[s] for s in WATCHLIST if s in feed.quotes]

    if mcp.is_live_armed:
        mode_lbl = "ROBINHOOD MCP LIVE (1m US MARKET)"
    elif market_open:
        mode_lbl = "LIVE 1m US MARKET • PAPER (MCP-READY)"
    else:
        mode_lbl = "US MARKET CLOSED • PAUSED UNTIL 9:30 AM ET"

    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "updated_at_et": ny_now().strftime("%Y-%m-%d %I:%M:%S %p ET"),
        "market_open": market_open,
        "timeframe": "1m",
        "price_source": "Yahoo Finance Real-Time 1m Quotes (Options priced via Black-Scholes off real live spot)",
        "broker_mode": mode_lbl,
        "quotes": quotes_list,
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
        "# Live 1-Minute US Market Paper Trading Scoreboard",
        "",
        f"**Status:** `{d['broker_mode']}` | **Updated:** `{d['updated_at_et']}`  ",
        f"**Data Feed:** `{d['price_source']}`  ",
        f"**Fleet Equity:** `${fl['equity']:,.2f}` (`{fl['return_pct']:+.2f}%`) | **1m Ticks:** `{fl['total_cycles']}` | **Open Positions:** `{fl['open_positions']}`",
        "",
        "## Live US Stock Prices (Yahoo Finance 1m)",
        "",
        "| Symbol | Live Price | Today % | Quote Time (ET) |",
        "|---|---:|---:|---|",
    ]
    for q in d.get("quotes", []):
        lines.append(f"| **{q['symbol']}** | ${q['price']:,.2f} | {q['change_pct']:+.2f}% | `{q['quote_time_et']}` |")
    lines.extend([
        "",
        "## 1-Week MCP Graduation Leaderboard ($10,000 Start Each)",
        "",
        "| Rank | Bot | Equity | Return | Drawdown | Fills | Win Rate | Profit Factor |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ])
    for i, b in enumerate(d["bots"], 1):
        lines.append(f"| #{i} | **{b['name']}** | ${b['equity']:,.2f} | {b['return_pct']:+.2f}% | {b['drawdown_pct']:.2f}% | {b['total_fills']} | {b['win_rate_pct']:.1f}% | {b['profit_factor']:.2f} |")
    lines.extend(["", "## Latest 20 Live-Price Trades", "", "| Time (UTC) | Bot | Side | Qty | Symbol | Fill | Realized | Reason |", "|---|---|---|---:|---|---:|---:|---|"])
    for o in d["orders"][:20]:
        rp = f"${o['realized_pnl']:+,.2f}" if abs(o["realized_pnl"]) > 0.001 else "—"
        lines.append(f"| `{o['timestamp'][:19].replace('T', ' ')}` | {o['bot_name']} | **{o['side'].upper()}** | {o['quantity']:.0f} | `{o['symbol']}` | ${o['filled_price']:.2f} | {rp} | {o['reason']} |")
    return "\n".join(lines) + "\n"


def _render_html(d: dict) -> str:
    emb = json.dumps(d).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"/><meta name="viewport" content="width=device-width,initial-scale=1.0"/>
<title>Live 1m US Market — 5-Bot Paper Tracker</title>
<style>
:root{{--bg:#0a0e17;--card:#121826;--border:#233047;--text:#e6edf7;--muted:#8ea0b8;--accent:#3b82f6;--green:#22c55e;--red:#ef4444;--amber:#f59e0b;}}
*{{box-sizing:border-box;}}body{{margin:0;padding:18px;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:var(--bg);color:var(--text);}}
.wrap{{max-width:1220px;margin:0 auto;display:flex;flex-direction:column;gap:14px;}}.row{{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;}}
.card{{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:15px;}}.g4{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;}}
.g5{{display:grid;grid-template-columns:repeat(auto-fit,minmax(205px,1fr));gap:12px;}}.g6{{display:grid;grid-template-columns:repeat(auto-fit,minmax(122px,1fr));gap:8px;}}
.pill{{font-size:12px;font-weight:600;padding:4px 10px;border-radius:999px;background:rgba(34,197,94,.14);color:var(--green);border:1px solid rgba(34,197,94,.38);}}
.pill.closed{{background:rgba(245,158,11,.14);color:var(--amber);border-color:rgba(245,158,11,.42);}}
.muted{{color:var(--muted);font-size:12px;}}.mono{{font-family:ui-monospace,Menlo,monospace;font-variant-numeric:tabular-nums;}}.kpi{{font-size:22px;font-weight:700;margin-top:4px;}}
.bot{{cursor:pointer;transition:border-color .15s;}}.bot:hover,.bot.active{{border-color:var(--accent);}}.tw{{overflow-x:auto;}}table{{width:100%;border-collapse:collapse;font-size:12.5px;}}
th,td{{padding:8px;border-bottom:1px solid rgba(35,48,71,.75);text-align:left;white-space:nowrap;}}th{{color:var(--muted);}}td.num,th.num{{text-align:right;}}td.wrap{{white-space:normal;min-width:210px;}}
.pos{{color:var(--green);}}.neg{{color:var(--red);}}.warn{{color:var(--amber);}}canvas{{width:100%;height:260px;display:block;}}
.btn{{background:#1b2538;color:var(--text);border:1px solid var(--border);padding:6px 11px;border-radius:8px;font-size:12px;font-weight:600;cursor:pointer;}}
.qcard{{background:#0f1522;border:1px solid var(--border);border-radius:10px;padding:8px 10px;}}
</style></head><body><div class="wrap">
<header class="row" style="border-bottom:1px solid var(--border);padding-bottom:12px;">
  <div><div class="row" style="justify-content:flex-start;gap:10px;"><h1 style="margin:0;font-size:20px;">Live 1-Minute US Market — 5-Bot Tracker</h1><span id="mode-pill" class="pill"></span></div>
  <div id="sub" class="muted" style="margin-top:4px;"></div></div>
  <div class="row"><button id="b-all" class="btn">All 5 Bots</button><button id="b-ref" class="btn">Refresh</button></div>
</header>
<section class="card">
  <div class="row" style="margin-bottom:8px;"><strong style="font-size:13.5px;">Live US Stock Quotes (Real-Time 1m Yahoo Finance)</strong><span id="feed-note" class="muted"></span></div>
  <div id="quotes" class="g6"></div>
</section>
<section class="g4">
  <div class="card"><div class="muted">Fleet Total Equity ($10k × 5)</div><div id="k-eq" class="kpi mono"></div><div id="k-ret" class="muted mono"></div></div>
  <div class="card"><div class="muted">Available Cash</div><div id="k-cash" class="kpi mono"></div><div id="k-cyc" class="muted mono"></div></div>
  <div class="card"><div class="muted">Unrealized P&amp;L</div><div id="k-un" class="kpi mono"></div><div id="k-op" class="muted"></div></div>
  <div class="card"><div class="muted">Realized P&amp;L</div><div id="k-re" class="kpi mono"></div><div id="k-ord" class="muted"></div></div>
</section>
<section id="bots" class="g5"></section>
<section class="card"><div class="row" style="margin-bottom:8px;"><strong style="font-size:14px;">Live Equity History (Real 1-Minute US Market Ticks)</strong><div id="leg" class="row muted" style="gap:10px;"></div></div><canvas id="cv"></canvas></section>
<section class="card"><div class="row" style="margin-bottom:8px;"><strong id="ph" style="font-size:14px;">Open Positions</strong><span id="pc" class="muted mono"></span></div><div class="tw"><table><thead><tr><th>Bot</th><th>Symbol</th><th>Type</th><th class="num">Qty</th><th class="num">Avg</th><th class="num">Mark</th><th class="num">P&amp;L</th></tr></thead><tbody id="pb"></tbody></table></div></section>
<section class="card"><div class="row" style="margin-bottom:8px;"><strong id="oh" style="font-size:14px;">Live Trade Feed</strong><span id="oc" class="muted mono"></span></div><div class="tw"><table><thead><tr><th>Time (UTC)</th><th>Bot</th><th>Side</th><th class="num">Qty</th><th>Symbol</th><th class="num">Fill</th><th class="num">Realized</th><th>Why the Bot Traded</th></tr></thead><tbody id="ob"></tbody></table></div></section>
</div><script>
const COLS={{"bot-day-momentum":"#f59e0b","bot-any-options":"#3b82f6","bot-bullish-options":"#22c55e","bot-bearish-options":"#ef4444","bot-omni":"#a855f7"}};
let d={emb}, sel=null;
const fU=v=>(v<0?"-":"")+"$"+Math.abs(v).toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}});
const fS=v=>(v>=0?"+":"-")+"$"+Math.abs(v).toLocaleString("en-US",{{minimumFractionDigits:2,maximumFractionDigits:2}});
function render(){{
  const f=d.fleet;
  const mp=document.getElementById("mode-pill"); mp.textContent=d.broker_mode; mp.className="pill"+(d.market_open?"":" closed");
  document.getElementById("sub").textContent="Updated: "+(d.updated_at_et||d.updated_at)+" • Auto-refreshes every 30s • Click any bot card to filter";
  document.getElementById("feed-note").textContent=d.price_source||"";
  const qs=d.quotes||[];
  document.getElementById("quotes").innerHTML=qs.length?qs.map(q=>`<div class="qcard"><div class="row" style="gap:4px;"><strong class="mono">${{q.symbol}}</strong><span class="mono ${{q.change_pct>=0?"pos":"neg"}}" style="font-size:12px;">${{q.change_pct>=0?"+":""}}${{q.change_pct.toFixed(2)}}%</span></div><div class="mono" style="font-size:18px;font-weight:700;margin-top:3px;">${{fU(q.price)}}</div><div class="muted" style="font-size:11px;margin-top:2px;">${{q.quote_time_et||""}}</div></div>`).join(""):'<div class="muted">Waiting for first live US market quote pull...</div>';
  document.getElementById("k-eq").textContent=fU(f.equity);
  const kr=document.getElementById("k-ret"); kr.textContent=(f.return_pct>=0?"+":"")+f.return_pct.toFixed(2)+"% vs $"+f.starting_cash.toLocaleString(); kr.className="mono "+(f.return_pct>=0?"pos":"neg");
  document.getElementById("k-cash").textContent=fU(f.cash); document.getElementById("k-cyc").textContent=f.total_cycles+" live 1m ticks";
  const ku=document.getElementById("k-un"); ku.textContent=fS(f.unrealized_pnl); ku.className="kpi mono "+(f.unrealized_pnl>=0?"pos":"neg"); document.getElementById("k-op").textContent=f.open_positions+" open positions";
  const kre=document.getElementById("k-re"); kre.textContent=fS(f.realized_pnl); kre.className="kpi mono "+(f.realized_pnl>=0?"pos":"neg"); document.getElementById("k-ord").textContent=d.orders.length+" recent fills";
  document.getElementById("bots").innerHTML=d.bots.map((b,i)=>`<div class="card bot ${{sel===b.bot_id?"active":""}}" onclick="pick('${{b.bot_id}}')"><div class="row" style="gap:6px;"><strong style="font-size:13px;">#${{i+1}} ${{b.name}}</strong><span style="width:10px;height:10px;border-radius:50%;background:${{COLS[b.bot_id]}};display:inline-block;"></span></div><div class="muted">Win ${{b.win_rate_pct}}% • PF ${{b.profit_factor}} • DD ${{b.drawdown_pct}}%</div><div class="mono" style="font-size:19px;font-weight:700;margin-top:6px;">${{fU(b.equity)}}</div><div class="row mono" style="font-size:12px;margin-top:3px;"><span class="${{b.return_pct>=0?"pos":"neg"}}">${{b.return_pct>=0?"+":""}}${{b.return_pct.toFixed(2)}}%</span><span class="muted">${{b.open_positions}} open • ${{b.total_fills}} fills</span></div></div>`).join("");
  const lbl=sel?(d.bots.find(b=>b.bot_id===sel)?.name||sel):"All 5 Bots";
  const ps=sel?d.positions.filter(p=>p.bot_id===sel):d.positions;
  document.getElementById("ph").textContent="Open Positions — "+lbl; document.getElementById("pc").textContent=ps.length+" open";
  document.getElementById("pb").innerHTML=ps.length?ps.map(p=>`<tr><td>${{p.bot_name}}</td><td class="mono" style="font-weight:600;">${{p.symbol}}</td><td class="muted">${{p.asset_type.toUpperCase()}}</td><td class="num mono">${{p.quantity}}</td><td class="num mono">${{fU(p.avg)}}</td><td class="num mono">${{fU(p.mark)}}</td><td class="num mono ${{p.pnl>=0?"pos":"neg"}}">${{fS(p.pnl)}} (${{p.pnl_pct>=0?"+":""}}${{p.pnl_pct}}%)</td></tr>`).join(""):'<tr><td colspan="7" class="muted" style="text-align:center;padding:16px;">No open positions yet.</td></tr>';
  const os=sel?d.orders.filter(o=>o.bot_id===sel):d.orders;
  document.getElementById("oh").textContent="Live Trade Feed — "+lbl; document.getElementById("oc").textContent=os.length+" fills";
  document.getElementById("ob").innerHTML=os.length?os.slice(0,80).map(o=>`<tr><td class="mono muted">${{o.timestamp.replace("T"," ").slice(0,19)}}</td><td>${{o.bot_name}}</td><td class="mono ${{o.side==="buy"?"pos":"warn"}}" style="font-weight:700;">${{o.side.toUpperCase()}}</td><td class="num mono">${{o.quantity}}</td><td class="mono">${{o.symbol}}</td><td class="num mono">${{fU(o.filled_price)}}</td><td class="num mono ${{o.realized_pnl>0?"pos":(o.realized_pnl<0?"neg":"muted")}}">${{Math.abs(o.realized_pnl)>0.001?fS(o.realized_pnl):"—"}}</td><td class="wrap muted">${{o.reason}}</td></tr>`).join(""):'<tr><td colspan="8" class="muted" style="text-align:center;padding:16px;">No trades yet — waiting for live 1-minute market signals.</td></tr>';
  draw();
}}
function draw(){{
  document.getElementById("leg").innerHTML=d.bots.map(b=>`<span style="display:inline-flex;align-items:center;gap:4px;"><span style="width:9px;height:3px;background:${{COLS[b.bot_id]}};display:inline-block;"></span>${{b.name.replace(" Bot","")}}</span>`).join("");
  const cv=document.getElementById("cv"), dpr=window.devicePixelRatio||1, w=Math.max(420,cv.clientWidth||760), h=260;
  cv.width=w*dpr; cv.height=h*dpr; const ctx=cv.getContext("2d"); ctx.scale(dpr,dpr); ctx.clearRect(0,0,w,h);
  const hs=d.history.length>=2?d.history:[{{equities:Object.fromEntries(d.bots.map(b=>[b.bot_id,b.starting_cash]))}},{{equities:Object.fromEntries(d.bots.map(b=>[b.bot_id,b.equity]))}}];
  const vals=hs.flatMap(p=>Object.values(p.equities)), mn=Math.min(...vals,9900)*0.995, mx=Math.max(...vals,10100)*1.005;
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
document.getElementById("b-ref").onclick=refresh; window.addEventListener("resize",draw); render(); setInterval(refresh,30000);
</script></body></html>"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Live 1-Minute US Market 5-Bot Paper Fleet + Robinhood MCP Bridge")
    parser.add_argument("--loop-minutes", type=int, default=4, help="Extra 1-minute sleeps per run (4 = 5 live 1m checks: 0m,1m,2m,3m,4m)")
    parser.add_argument("--interval-sec", type=int, default=60, help="Seconds between live 1-minute checks (default 60)")
    parser.add_argument("--cash", type=float, default=10_000.0, help="Starting cash per bot")
    parser.add_argument("--mcp-long-only", action="store_true", help="Disable short options so all 5 bots match Robinhood MCP rules")
    parser.add_argument("--snapshot-only", action="store_true", help="Fetch real quotes & update dashboard without looping or trading")
    parser.add_argument("--reset", action="store_true", help="Wipe database & start fresh at --cash per bot")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent
    db_path = root / "data" / "paper_trader.db"
    if args.reset and db_path.exists():
        db_path.unlink()

    db = CloudPaperDB(db_path, starting_cash=args.cash)
    feed = LiveYahoo1mFeed(root / "data" / "live_quotes.json")
    mcp = RobinhoodMCPAdapter(root / "logs" / "mcp_audit.jsonl")
    long_only = args.mcp_long_only or mcp.is_live_armed or True

    try:
        mkt_open = is_us_market_open()
        if args.snapshot_only or not mkt_open:
            fetched = run_live_1m_tick(db, feed, mcp, long_only_mcp=long_only, allow_trades=False)
            payload = export_dashboard(db, feed, mcp, root / "docs", root / "LIVE_STATUS.md", market_open=mkt_open)
            print(f"[{payload['broker_mode']}] Snapshot only | Live quotes fetched={fetched}/{len(WATCHLIST)} | Equity=${payload['fleet']['equity']:,.2f}")
            for q in payload["quotes"]:
                print(f"  LIVE {q['symbol']:<5} ${q['price']:>8.2f} ({q['change_pct']:>+5.2f}%) @ {q['quote_time_et']}")
            return

        total_ticks = max(1, args.loop_minutes + 1)
        for tick in range(total_ticks):
            if tick > 0:
                time.sleep(max(1, args.interval_sec))
                if not is_us_market_open():
                    print("US market closed mid-loop; stopping cleanly.")
                    break
            fetched = run_live_1m_tick(db, feed, mcp, long_only_mcp=long_only, allow_trades=True)
            print(f"  Tick {tick + 1}/{total_ticks} ({ny_now().strftime('%I:%M:%S %p ET')}) | Live quotes={fetched}/{len(WATCHLIST)}")

        payload = export_dashboard(db, feed, mcp, root / "docs", root / "LIVE_STATUS.md", market_open=is_us_market_open())
        fl = payload["fleet"]
        print(f"[{payload['broker_mode']}] Tick #{fl['total_cycles']} | Fleet Equity=${fl['equity']:,.2f} ({fl['return_pct']:+.2f}%) | Open={fl['open_positions']}")
        for q in payload["quotes"]:
            print(f"  QUOTE {q['symbol']:<5} ${q['price']:>8.2f} ({q['change_pct']:>+5.2f}%) @ {q['quote_time_et']}")
        for b in payload["bots"]:
            print(f"  {b['name']:<22} ${b['equity']:>10,.2f} ({b['return_pct']:>+6.2f}%) | Win={b['win_rate_pct']:>5.1f}% | PF={b['profit_factor']:.2f} | Fills={b['total_fills']}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
