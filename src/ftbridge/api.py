"""
freqtrade-compatible REST API (api/v1) over a `Bridge`, so that FreqUI and other freqtrade API clients
can talk to a bot that runs on another engine.

Response shapes follow freqtrade 2026.10 (api_version 2.51).  The endpoints of freqtrade's trading
mode are implemented; the ones of its webserver mode (backtesting, data download, pairlist evaluation)
are not.  Errors are answered the way freqtrade answers an RPCException.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import secrets
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

API_VERSION = 2.51
FT_VERSION = "2026.10"


# ------------------------------------------------------------------ helpers
def _fmt(ts_ms: int | None) -> str | None:
    if ts_ms is None:
        return None
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _humanize(ts_ms: int | None) -> str:
    if not ts_ms:
        return ""
    sec = max(0, time.time() - ts_ms / 1000)
    for unit, size in (("year", 365 * 86400), ("month", 30 * 86400), ("day", 86400), ("hour", 3600), ("minute", 60)):
        n = int(sec // size)
        if n >= 1:
            return f"{'a' if n == 1 and unit != 'hour' else 'an' if n == 1 else n} {unit}{'' if n == 1 else 's'} ago"
    return "just now"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _jwt_encode(payload: dict, secret: str) -> str:
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = _b64(hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


def _jwt_decode(token: str, secret: str) -> dict | None:
    try:
        head, body, sig = token.split(".")
        good = _b64(hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, good):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


class RPCError(Exception):
    """Answered as freqtrade answers an RPCException: 502 {"error": "Error querying <path>: <message>"}."""
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _clean(obj):
    """JSON has no NaN/inf: freqtrade sends null for those."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    return obj


# ------------------------------------------------------------ trade shapes
class Shapes:
    def __init__(self, bot) -> None:
        self.bot = bot

    @property
    def cfg(self) -> dict:
        return self.bot.config

    def order(self, o, pair: str, full: bool = False, funding: float | None = None) -> dict:
        avg = o["average"] if o["average"] is not None else o["price"]
        d = self._order(o, pair, avg)
        if full:
            d.update({"order_date": _fmt(o["ts"]), "price": o["price"], "average": o["average"],
                      "ft_is_entry": bool(o["is_entry"]), "order_filled_date": _fmt(o["filled_ts"]),
                      "funding_fee": None if o["is_entry"] else funding})
        return d

    @staticmethod
    def _order(o, pair: str, avg) -> dict:
        return {
            "pair": pair, "order_id": o["order_id"], "status": o["status"],
            "remaining": max(0.0, o["amount"] - o["filled"]), "amount": o["amount"], "safe_price": avg,
            "cost": o["cost"] if o["filled"] else (o["amount"] * avg if avg else 0.0), "filled": o["filled"],
            "ft_order_side": o["side"], "order_type": o["order_type"], "is_open": o["status"] == "open",
            "order_timestamp": o["ts"], "order_filled_timestamp": o["filled_ts"],
            "ft_fee_base": None, "ft_order_tag": o["tag"],
        }

    def trade(self, t, *, extended: bool = False) -> dict:
        """extended=True: the /status and /trade/{id} shape; False: the /trades list shape (trade.to_json)."""
        led = self.bot.ledger
        cfg = self.cfg
        pair = t["pair"]
        base, quote = pair.split("/")[0], pair.split("/")[1].split(":")[0]
        orders = led.orders(t["id"])
        is_open = bool(t["is_open"])
        lev = t["leverage"] or 1.0
        fee = t["fee_rate"] or 0.0
        if t["is_short"]:
            open_value = t["entry_cost"] - t["fee_open_cost"]
        else:
            open_value = t["entry_cost"] + t["fee_open_cost"]
        rate = (self.bot.last_price(pair) or t["open_rate"]) if is_open else t["close_rate"]
        if is_open:
            profit_abs, ratio = led.open_profit(t, rate) if t["amount"] > 0 else (0.0, 0.0)
        else:
            profit_abs, ratio = t["close_profit_abs"], t["close_profit"]
        stoploss = cfg.get("stoploss", -0.99)
        pdec = cfg.get("price_decimals", {}).get(pair, 8)
        stop_abs = round(t["open_rate"] * (1 + stoploss / lev), pdec) if not t["is_short"] else round(
            t["open_rate"] * (1 - stoploss / lev), pdec)
        d = {
            "trade_id": t["id"], "pair": pair, "base_currency": base, "quote_currency": quote,
            "is_open": is_open, "is_short": bool(t["is_short"]), "exchange": cfg.get("exchange", "binance"),
            "amount": t["amount"], "amount_requested": t["amount_requested"],
            "stake_amount": t["stake_amount"], "max_stake_amount": t["max_stake_amount"],
            "strategy": t["strategy"], "enter_tag": t["enter_tag"], "timeframe": cfg.get("timeframe_min", 240),
            "fee_open": fee, "fee_open_cost": t["fee_open_cost"], "fee_open_currency": quote,
            "fee_close": fee, "fee_close_cost": None if is_open else t["fee_close_cost"],
            "fee_close_currency": None if is_open else quote,
            "open_date": _fmt(t["open_ts"]), "open_timestamp": t["open_ts"],
            "open_fill_date": _fmt(t["open_fill_ts"]), "open_fill_timestamp": t["open_fill_ts"],
            "open_rate": t["open_rate"], "open_rate_requested": t["open_rate_requested"],
            "open_trade_value": open_value,
            "close_date": _fmt(t["close_ts"]), "close_timestamp": t["close_ts"],
            "close_rate": t["close_rate"], "close_rate_requested": t["close_rate_requested"],
            "close_profit": t["close_profit"],
            "close_profit_pct": None if is_open else round(t["close_profit"] * 100, 2),
            "close_profit_abs": t["close_profit_abs"],
            "profit_ratio": ratio, "profit_pct": round(ratio * 100, 2), "profit_abs": profit_abs,
            "profit_fiat": profit_abs,
            "realized_profit": 0.0 if is_open else t["close_profit_abs"],
            "realized_profit_ratio": None if is_open else t["close_profit"],
            "exit_reason": None if is_open else t["exit_reason"],
            "exit_order_status": None if is_open else "closed",
            "stop_loss_abs": stop_abs, "stop_loss_ratio": stoploss, "stop_loss_pct": stoploss * 100,
            "stoploss_last_update": None, "stoploss_last_update_timestamp": None,
            "initial_stop_loss_abs": stop_abs, "initial_stop_loss_ratio": stoploss,
            "initial_stop_loss_pct": stoploss * 100,
            "min_rate": t["min_rate"], "max_rate": t["max_rate"],
            "nr_of_successful_entries": t["n_entries"], "nr_of_successful_exits": t["n_exits"],
            "has_open_orders": any(o["status"] == "open" for o in orders),
            "orders": [self.order(o, pair, full=not extended, funding=t["funding_fees"]) for o in orders],
            "leverage": lev, "interest_rate": 0.0, "liquidation_price": None,
            "funding_fees": t["funding_fees"], "trading_mode": cfg.get("trading_mode", "futures"),
            "amount_precision": t["amount_precision"], "price_precision": t["price_precision"],
            "precision_mode": 4,
        }
        if not extended:
            del d["profit_fiat"]
            dur = None if is_open else (t["close_ts"] - t["open_ts"]) // 1000
            d.update({"contract_size": 1.0, "precision_mode_price": 4,
                      "trade_duration": None if dur is None else dur // 60, "trade_duration_s": dur})
        else:
            dist = stop_abs - rate
            entry_dist, entry_ratio = led._profit(t, t["exit_cost"] + (t["amount"] if is_open else 0.0) * stop_abs
                                                  if is_open else t["exit_amount"] * stop_abs,
                                                  (t["amount"] if is_open else t["exit_amount"]) * stop_abs * fee)
            d.update({
                "stoploss_current_dist": dist,
                "stoploss_current_dist_pct": round(dist / rate * 100, 2) if rate else None,
                "stoploss_current_dist_ratio": dist / rate if rate else None,
                "stoploss_entry_dist": entry_dist, "stoploss_entry_dist_ratio": entry_ratio,
                "current_rate": rate,
                "total_profit_abs": profit_abs if is_open else 0.0,
                "total_profit_fiat": profit_abs if is_open else 0.0,
                "total_profit_ratio": (profit_abs / t["max_stake_amount"] * lev if t["max_stake_amount"] else None)
                if is_open else None,
            })
        return d

    def wallet(self) -> dict:
        return self.bot.wallet()


# --------------------------------------------------------------- the app
def create_app(bot, *, username: str, password: str, jwt_secret: str | None = None,
               ws_token: str | None = None, cors_origins: list[str] | None = None,
               ui_dir: str | None = None, read_only: bool = False) -> FastAPI:
    """The freqtrade API over `bot` (a Bridge). `read_only=True` serves a bot nothing here may steer (one whose engine
    takes no commands, or one only to be watched): every route that would change the bot, its state, its trades, its
    blacklist or its locks answers 403 after the login is checked, and show_config offers no manual entry. Signing in,
    every read, `POST pair_candles` and `POST trades/{id}/reload` (which changes nothing here) still work."""
    jwt_secret = jwt_secret or secrets.token_hex(32)
    shapes = Shapes(bot)
    app = FastAPI(title="freqtrade-compatible API", docs_url=None, redoc_url=None, openapi_url=None)
    if cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=cors_origins, allow_credentials=True,
                           allow_methods=["*"], allow_headers=["*"])

    def _basic_ok(request: Request) -> bool:
        head = request.headers.get("authorization", "")
        if not head.lower().startswith("basic "):
            return False
        try:
            user, _, pwd = base64.b64decode(head[6:]).decode().partition(":")
        except Exception:
            return False
        return hmac.compare_digest(user, username) and hmac.compare_digest(pwd, password)

    def _bearer(request: Request, kind: str) -> bool:
        head = request.headers.get("authorization", "")
        if not head.lower().startswith("bearer "):
            return False
        payload = _jwt_decode(head[7:], jwt_secret)
        return bool(payload and payload.get("type") == kind)

    def auth(request: Request) -> None:
        if _basic_ok(request) or _bearer(request, "access"):
            return
        raise HTTPException(status_code=401, detail="Unauthorized", headers={"WWW-Authenticate": "Basic"})

    def writable() -> None:
        if read_only:
            raise HTTPException(status_code=403, detail="This bot is read-only here: its API takes no commands.")

    steer = [Depends(auth), Depends(writable)]      # every route that changes the bot

    def _token(kind: str, minutes: int) -> str:
        return _jwt_encode({"identity": {"u": username}, "type": kind, "iat": int(time.time()),
                            "exp": int(time.time() + minutes * 60)}, jwt_secret)

    pre = "/api/v1"

    # ------------------------------------------------------------ public
    @app.get(f"{pre}/ping")
    def ping():
        return {"status": "pong"}

    @app.post(f"{pre}/token/login")
    def login(request: Request):
        if not _basic_ok(request):
            raise HTTPException(status_code=401, detail="Incorrect username or password")
        return {"access_token": _token("access", 15), "refresh_token": _token("refresh", 60 * 24 * 30)}

    @app.post(f"{pre}/token/refresh")
    def refresh(request: Request):
        if not _bearer(request, "refresh"):
            raise HTTPException(status_code=401, detail="Unauthorized")
        return {"access_token": _token("access", 15)}

    # --------------------------------------------------------------- info
    @app.get(f"{pre}/version", dependencies=[Depends(auth)])
    def version():
        return {"version": FT_VERSION}

    @app.get(f"{pre}/show_config", dependencies=[Depends(auth)])
    def show_config():
        c = bot.config
        tf_min = c.get("timeframe_min", 240)
        return {
            "version": FT_VERSION, "strategy_version": c.get("strategy_version"), "api_version": API_VERSION,
            "dry_run": bool(c.get("dry_run", True)), "trading_mode": c.get("trading_mode", "futures"),
            "margin_mode": c.get("margin_mode", "isolated"), "short_allowed": bool(c.get("short_allowed", False)),
            "stake_currency": c.get("stake_currency", "USDT"), "stake_amount": str(c.get("stake_amount", "unlimited")),
            "available_capital": None, "stake_currency_decimals": 3,
            "max_open_trades": float(c.get("max_open_trades", 1)),
            "minimal_roi": c.get("minimal_roi", {"0": 100}), "stoploss": c.get("stoploss", -0.99),
            "stoploss_on_exchange": False, "trailing_stop": False, "trailing_stop_positive": None,
            "trailing_stop_positive_offset": 0.0, "trailing_only_offset_is_reached": False,
            "unfilledtimeout": {"entry": 10, "exit": 30, "unit": "minutes", "exit_timeout_count": 0},
            "order_types": {"entry": "market", "exit": "market", "emergency_exit": "market", "force_exit": "market",
                            "force_entry": "market", "stoploss": "market", "stoploss_on_exchange": False},
            "use_custom_stoploss": False, "timeframe": c.get("timeframe", "4h"),
            "timeframe_ms": tf_min * 60_000, "timeframe_min": tf_min, "exchange": c.get("exchange", "binance"),
            "demo_trading": False, "strategy": c.get("strategy", ""),
            "force_entry_enable": bool(c.get("force_entry_enable", False)) and not read_only,
            "exit_pricing": {"price_side": "other", "use_order_book": True, "order_book_top": 1},
            "entry_pricing": {"price_side": "other", "ask_last_balance": 0, "use_order_book": True, "order_book_top": 1,
                              "check_depth_of_market": {"enabled": False, "bids_to_ask_delta": 1}},
            "bot_name": c.get("bot_name", "bot"), "state": bot.state,
            "runmode": "dry_run" if c.get("dry_run", True) else "live",
            "position_adjustment_enable": False, "max_entry_position_adjustment": -1,
        }

    @app.get(f"{pre}/health", dependencies=[Depends(auth)])
    def health():
        def iso(ts):
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        first = float(bot.ledger.get("bot_start_time", bot.start_ts))
        return {"last_process": iso(bot.last_process_ts), "last_process_ts": int(bot.last_process_ts),
                "bot_start": iso(first), "bot_start_ts": int(first),
                "bot_startup": iso(bot.start_ts), "bot_startup_ts": int(bot.start_ts)}

    @app.get(f"{pre}/sysinfo", dependencies=[Depends(auth)])
    def sysinfo():
        n = os.cpu_count() or 1
        l1, l5, l15 = os.getloadavg()
        pct = round(min(100.0, l1 / n * 100), 1)
        ram = 0.0
        try:
            mem = dict(line.split(":")[:2] for line in open("/proc/meminfo").read().splitlines() if ":" in line)
            tot, avail = float(mem["MemTotal"].split()[0]), float(mem["MemAvailable"].split()[0])
            ram = round((1 - avail / tot) * 100, 1)
        except Exception:
            pass
        return {"cpu_pct": [pct] * n, "cpu_load": [{"cpu": i, "pct": pct} for i in range(n)],
                "cpu_load_avg": {"1m": l1, "5m": l5, "15m": l15}, "cpu_count": n, "cpu_avg": pct, "ram_pct": ram}

    @app.get(f"{pre}/logs", dependencies=[Depends(auth)])
    def logs(limit: int | None = None):
        rows = bot.logs(limit or 100)
        return {"log_count": len(rows), "logs": rows}

    # ------------------------------------------------------------- trades
    @app.get(f"{pre}/status", dependencies=[Depends(auth)])
    def status():
        return _clean([shapes.trade(t, extended=True) for t in bot.ledger.trades(is_open=True)])

    @app.get(f"{pre}/trades", dependencies=[Depends(auth)])
    def trades(limit: int = 500, offset: int = 0, order_by_id: bool = True):
        closed = bot.ledger.trades(is_open=False)
        rows = closed if order_by_id else sorted(closed, key=lambda t: t["close_ts"] or 0, reverse=True)
        page = rows[offset: offset + limit] if limit else rows[offset:]
        return _clean({"trades": [shapes.trade(t) for t in page], "trades_count": len(page), "offset": offset,
                       "total_trades": len(closed)})

    @app.get(f"{pre}/trade/{{tradeid}}", dependencies=[Depends(auth)])
    def trade(tradeid: int):
        t = bot.ledger.trade(tradeid)
        if t is None:
            raise HTTPException(status_code=404, detail="Trade not found.")
        return _clean(shapes.trade(t, extended=True))

    @app.get(f"{pre}/trades/open/custom-data", dependencies=[Depends(auth)])
    def open_custom_data():
        return []

    @app.get(f"{pre}/trades/{{trade_id}}/custom-data", dependencies=[Depends(auth)])
    def custom_data(trade_id: int):
        return []

    @app.get(f"{pre}/count", dependencies=[Depends(auth)])
    def count():
        opens = bot.ledger.trades(is_open=True)
        return {"current": len(opens), "max": int(bot.config.get("max_open_trades", 1)),
                "total_stake": sum(t["stake_amount"] for t in opens)}

    @app.get(f"{pre}/balance", dependencies=[Depends(auth)])
    def balance():
        w = shapes.wallet()
        stake = bot.config.get("stake_currency", "USDT")
        cur = [{"currency": stake, "free": w["free"], "balance": w["total"], "used": w["tied"],
                "bot_owned": w["available"], "est_stake": w["free"], "est_stake_bot": w["available"], "stake": stake,
                "side": "long", "is_position": False, "position": 0.0, "is_bot_managed": True}]
        total, total_bot = w["free"], w["available"]
        for t in w["open"]:
            rate = bot.last_price(t["pair"]) or t["open_rate"]
            lev = t["leverage"] or 1.0
            coll = t["stake_amount"]
            est = (rate * t["amount"] - coll * (lev - 1)) if not t["is_short"] else (coll * (1 + lev) - rate * t["amount"])
            total += est
            total_bot += est
            cur.append({"currency": t["pair"], "free": 0.0, "balance": 0.0, "used": 0.0, "bot_owned": 0.0,
                        "est_stake": est, "est_stake_bot": est, "stake": stake,
                        "side": "short" if t["is_short"] else "long", "is_position": True, "position": t["amount"],
                        "is_bot_managed": True})
        start_cap = w["start"] * w["ratio"]
        r = total_bot / start_cap - 1 if start_cap else 0.0
        return _clean({
            "currencies": cur, "total": total, "total_bot": total_bot, "symbol": "USD", "value": total,
            "value_bot": total_bot, "stake": stake,
            "note": "Simulated balances" if bot.config.get("dry_run", True) else "",
            "starting_capital": start_cap, "starting_capital_ratio": r, "starting_capital_pct": round(r * 100, 2),
            "starting_capital_fiat": start_cap, "starting_capital_fiat_ratio": r,
            "starting_capital_fiat_pct": round(r * 100, 2)})

    @app.get(f"{pre}/historic_balance", dependencies=[Depends(auth)])
    def historic_balance():
        """Daily wallet snapshots at 00:00 UTC. Stored snapshots (live node) win; otherwise realised balance."""
        w = shapes.wallet()
        first = int(float(bot.ledger.get("bot_start_time", bot.start_ts)) * 1000)
        closed = sorted(_closed(), key=lambda t: t["close_ts"])
        if closed:
            first = min(first, closed[0]["open_ts"])
        stored = json.loads(bot.ledger.get("wallet_history", "{}") or "{}")
        day = 86_400_000
        t = (first // day + 1) * day
        now = int(time.time() * 1000)
        rows, cum, i = [], 0.0, 0
        while t <= now:
            while i < len(closed) and closed[i]["close_ts"] <= t:
                cum += closed[i]["close_profit_abs"]
                i += 1
            total = stored.get(str(t), w["start"] + cum)
            rows.append([datetime.fromtimestamp(t / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), t, total])
            t += day
        return {"columns": ["date", "__date_ts", "total_quote"], "length": len(rows), "data": rows,
                "capture_start_ts": first}

    # -------------------------------------------------------------- stats
    def _closed():
        return bot.ledger.trades(is_open=False)

    @app.get(f"{pre}/profit", dependencies=[Depends(auth)])
    def profit():
        led = bot.ledger
        w = shapes.wallet()
        start_cap = w["start"] * w["ratio"]
        closed, opens = _closed(), w["open"]
        allt = sorted(closed + opens, key=lambda t: t["id"])
        cl_abs = [t["close_profit_abs"] for t in closed]
        cl_ratio = [t["close_profit"] for t in closed]
        op = [led.open_profit(t, bot.last_price(t["pair"]) or t["open_rate"]) for t in opens]
        all_abs = cl_abs + [p[0] for p in op]
        all_ratio = cl_ratio + [p[1] for p in op]
        wins = [p for p in cl_abs if p > 0]
        losses = [p for p in cl_abs if p < 0]
        durations = [(t["close_ts"] - t["open_ts"]) / 1000 for t in closed]
        by_pair: dict = {}
        for t in closed:
            e = by_pair.setdefault(t["pair"], [0.0, 0.0, 0.0])
            e[0] += t["close_profit_abs"]
            e[1] += t["stake_amount"]
        best = max(((p, v[0] / v[1] if v[1] else 0.0, v[0]) for p, v in by_pair.items()), key=lambda x: x[1], default=None)
        n = len(closed)
        avg_win = sum(wins) / len(wins) if wins else 0.0
        avg_loss = abs(sum(losses)) / len(losses) if losses else 0.0
        expectancy = (len(wins) / n) * avg_win - (len(losses) / n) * avg_loss if n else 0.0
        expectancy_ratio = ((1 + avg_win / avg_loss) * (len(wins) / n) - 1) if (n and avg_loss > 0) else 100.0
        first, last = (allt[0]["open_ts"], allt[-1]["open_ts"]) if allt else (None, None)
        days = max(1, int((last - first) / 86_400_000)) if allt else 1
        rel = [p / start_cap for p in cl_abs] if start_cap else []

        def ann(mean_, denom):
            return float(mean_ / denom * math.sqrt(365)) if denom and not math.isnan(denom) else -100.0
        if n and first != last:
            mean_ret = sum(rel) / days
            sharpe = ann(mean_ret, statistics.pstdev(rel) if len(rel) > 0 else 0.0)
            down = [p / start_cap for p in losses]
            sortino = ann(mean_ret, statistics.pstdev(down) if down else float("nan"))
        else:
            sharpe = sortino = 0
        if n > 1 and statistics.stdev(rel) != 0:
            sqn = round(math.sqrt(n) * (sum(rel) / n) / statistics.stdev(rel), 4)
        else:
            sqn = 0.0 if n == 0 else -100.0
        # drawdown on cumulative closed profit, ordered by close date
        dd = {"max_rel": 0.0, "max_abs": 0.0, "hi_ts": None, "lo_ts": None, "hi_val": 0.0, "lo_val": 0.0,
              "cur_rel": 0.0, "cur_abs": 0.0, "cur_hi": 0.0, "cur_hi_ts": None}
        cum = hi = 0.0
        hi_ts = None
        for t in sorted(closed, key=lambda t: t["close_ts"]):
            cum += t["close_profit_abs"]
            if cum > hi:
                hi, hi_ts = cum, t["close_ts"]
            if hi_ts is None:
                hi_ts = t["close_ts"]
            d_abs = hi - cum
            d_rel = d_abs / (start_cap + hi) if start_cap + hi else 0.0
            if d_abs > dd["max_abs"]:
                dd.update(max_abs=d_abs, max_rel=d_rel, hi_ts=hi_ts, lo_ts=t["close_ts"], hi_val=hi, lo_val=cum)
            dd.update(cur_abs=d_abs, cur_rel=d_rel, cur_hi=hi, cur_hi_ts=hi_ts)
        final_balance = (w["total"]) * w["ratio"]
        cagr = (final_balance / start_cap) ** (1 / (days / 365)) - 1 if start_cap and final_balance > 0 else 0.0
        calmar = ann(sum(rel) / days, dd["max_rel"]) / math.sqrt(365) * math.sqrt(365) if n and dd["max_rel"] else 0.0
        if n and dd["max_rel"]:
            calmar = (sum(rel) / days * 365) / dd["max_rel"]
        volume = sum(o["cost"] for o in led.orders() if o["filled"])
        bot_start = int(float(led.get("bot_start_time", bot.start_ts)) * 1000)
        return _clean({
            "profit_closed_coin": round(sum(cl_abs), 8),
            "profit_closed_percent_mean": round((sum(cl_ratio) / n if n else 0.0) * 100, 2),
            "profit_closed_ratio_mean": sum(cl_ratio) / n if n else 0.0,
            "profit_closed_percent_sum": round(sum(cl_ratio) * 100, 2), "profit_closed_ratio_sum": sum(cl_ratio),
            "profit_closed_percent": round(sum(cl_abs) / start_cap * 100, 2) if start_cap else 0.0,
            "profit_closed_ratio": sum(cl_abs) / start_cap if start_cap else 0.0,
            "profit_closed_fiat": sum(cl_abs),
            "profit_all_coin": round(sum(all_abs), 8),
            "profit_all_percent_mean": round((sum(all_ratio) / len(all_ratio) if all_ratio else 0.0) * 100, 2),
            "profit_all_ratio_mean": sum(all_ratio) / len(all_ratio) if all_ratio else 0.0,
            "profit_all_percent_sum": round(sum(all_ratio) * 100, 2), "profit_all_ratio_sum": sum(all_ratio),
            "profit_all_percent": round(sum(all_abs) / start_cap * 100, 2) if start_cap else 0.0,
            "profit_all_ratio": sum(all_abs) / start_cap if start_cap else 0.0,
            "profit_all_fiat": sum(all_abs),
            "trade_count": len(allt), "closed_trade_count": n,
            "first_trade_date": _fmt(first) or "", "first_trade_humanized": _humanize(first),
            "first_trade_timestamp": first or 0,
            "latest_trade_date": _fmt(last) or "", "latest_trade_humanized": _humanize(last),
            "latest_trade_timestamp": last or 0,
            "avg_duration": str(timedelta(seconds=sum(durations) / (len(durations) or 1))).split(".")[0],
            "best_pair": best[0] if best else "", "best_rate": round(best[1] * 100, 2) if best else 0,
            "best_pair_profit_ratio": best[1] if best else 0, "best_pair_profit_abs": best[2] if best else 0,
            "winning_trades": len(wins), "losing_trades": len(losses),
            "profit_factor": sum(wins) / abs(sum(losses)) if losses else None,
            "winrate": len(wins) / n if n else 0, "expectancy": expectancy, "expectancy_ratio": expectancy_ratio,
            "sharpe": sharpe, "sortino": sortino, "sqn": sqn, "calmar": calmar, "cagr": cagr,
            "max_drawdown": dd["max_rel"], "max_drawdown_abs": dd["max_abs"],
            "max_drawdown_start": _fmt(dd["hi_ts"]) or "", "max_drawdown_start_timestamp": dd["hi_ts"] or 0,
            "max_drawdown_end": _fmt(dd["lo_ts"]) or "", "max_drawdown_end_timestamp": dd["lo_ts"] or 0,
            "current_drawdown": dd["cur_rel"], "current_drawdown_abs": dd["cur_abs"],
            "current_drawdown_high": dd["cur_hi"],
            "current_drawdown_start": _fmt(dd["cur_hi_ts"]) or "",
            "current_drawdown_start_timestamp": dd["cur_hi_ts"] or 0,
            "trading_volume": volume, "bot_start_timestamp": bot_start, "bot_start_date": _fmt(bot_start) or "",
        })

    @app.get(f"{pre}/profit_all", dependencies=[Depends(auth)])
    def profit_all():
        p = profit()
        return {"all": p, "long": p, "short": None}

    def _timeunit(timescale: int, unit: str):
        closed = _closed()
        w = shapes.wallet()
        now = datetime.now(timezone.utc)
        buckets = []
        for i in range(timescale):
            if unit == "day":
                start = (now - timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
                end = start + timedelta(days=1)
            elif unit == "week":
                monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
                start = monday - timedelta(weeks=i)
                end = start + timedelta(weeks=1)
            else:
                y, m = now.year, now.month - i
                while m <= 0:
                    y, m = y - 1, m + 12
                start = datetime(y, m, 1, tzinfo=timezone.utc)
                end = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=timezone.utc)
            buckets.append((start, end))
        data = []
        total_bot = w["total"] * w["ratio"]
        later = 0.0                                   # profit booked after the bucket (walking back from today)
        for start, end in buckets:
            s_ms, e_ms = start.timestamp() * 1000, end.timestamp() * 1000
            rows = [t for t in closed if s_ms <= t["close_ts"] < e_ms]
            p = sum(t["close_profit_abs"] for t in rows)
            starting = total_bot - later - p
            data.append({"date": start.strftime("%Y-%m-%d"), "abs_profit": p,
                         "rel_profit": p / starting if starting else 0.0, "starting_balance": starting,
                         "fiat_value": p, "trade_count": len(rows)})
            later += p
        return {"data": data, "fiat_display_currency": "USD", "stake_currency": bot.config.get("stake_currency", "USDT")}

    @app.get(f"{pre}/daily", dependencies=[Depends(auth)])
    def daily(timescale: int = 7):
        return _timeunit(timescale, "day")

    @app.get(f"{pre}/weekly", dependencies=[Depends(auth)])
    def weekly(timescale: int = 4):
        return _timeunit(timescale, "week")

    @app.get(f"{pre}/monthly", dependencies=[Depends(auth)])
    def monthly(timescale: int = 3):
        return _timeunit(timescale, "month")

    def _group(key_fn, key_name: str, extra: bool = False):
        w = shapes.wallet()
        start_cap = w["start"] * w["ratio"]
        acc: dict = {}
        for t in _closed():
            e = acc.setdefault(key_fn(t), [0.0, 0.0, 0])
            e[0] += t["close_profit_abs"]
            e[1] += t["close_profit"]
            e[2] += 1
        rows = []
        for k, (p_abs, p_ratio_sum, cnt) in acc.items():
            ratio = p_abs / start_cap if start_cap else 0.0
            row = {"profit_ratio": ratio, "profit_pct": round(ratio * 100, 2), "profit_abs": p_abs, "count": cnt,
                   key_name: k}
            if extra:
                row["profit"] = round(ratio * 100, 2)
            rows.append(row)
        return sorted(rows, key=lambda r: r["profit_abs"], reverse=True)

    @app.get(f"{pre}/performance", dependencies=[Depends(auth)])
    def performance():
        return _group(lambda t: t["pair"], "pair", extra=True)

    @app.get(f"{pre}/entries", dependencies=[Depends(auth)])
    def entries(pair: str | None = None):
        return _group(lambda t: t["enter_tag"] or "Other", "enter_tag")

    @app.get(f"{pre}/exits", dependencies=[Depends(auth)])
    def exits(pair: str | None = None):
        return _group(lambda t: t["exit_reason"] or "Other", "exit_reason")

    @app.get(f"{pre}/mix_tags", dependencies=[Depends(auth)])
    def mix_tags(pair: str | None = None):
        return _group(lambda t: f"{t['enter_tag'] or 'Other'} {t['exit_reason'] or 'Other'}", "mix_tag")

    @app.get(f"{pre}/stats", dependencies=[Depends(auth)])
    def stats():
        reasons: dict = {}
        dur: dict = {"wins": [], "draws": [], "losses": []}
        for t in _closed():
            p = t["close_profit_abs"]
            k = "wins" if p > 0 else "losses" if p < 0 else "draws"
            reasons.setdefault(t["exit_reason"] or "Other", {"wins": 0, "losses": 0, "draws": 0})[k] += 1
            dur[k].append((t["close_ts"] - t["open_ts"]) / 1000)
        return {"exit_reasons": reasons,
                "durations": {k: (sum(v) / len(v) if v else None) for k, v in dur.items()}}

    # -------------------------------------------------------------- pairs
    @app.get(f"{pre}/whitelist", dependencies=[Depends(auth)])
    def whitelist():
        wl = list(bot.config.get("whitelist", []))
        return {"whitelist": wl, "length": len(wl), "method": ["StaticPairList"]}

    def _blacklist(errors: dict | None = None) -> dict:
        bl = bot.blacklist()
        return {"blacklist": bl, "blacklist_expanded": bot.blacklist_expanded(), "errors": errors or {},
                "length": len(bl), "method": ["StaticPairList"]}

    @app.get(f"{pre}/blacklist", dependencies=[Depends(auth)])
    def blacklist():
        return _blacklist()

    @app.post(f"{pre}/blacklist", dependencies=steer)
    async def blacklist_add(request: Request):
        body = await request.json()
        return _blacklist(bot.blacklist_add([str(p) for p in body.get("blacklist", [])]))

    @app.delete(f"{pre}/blacklist", dependencies=steer)
    def blacklist_delete(pairs_to_delete: list[str] = Query(default=[])):
        return _blacklist(bot.blacklist_remove(pairs_to_delete))

    def _locks() -> dict:
        rows = [{"id": r["id"], "active": r["active"], "lock_end_time": _fmt(r["until"]),
                 "lock_end_timestamp": r["until"], "lock_time": _fmt(r["time"]), "lock_timestamp": r["time"],
                 "pair": r["pair"], "side": r["side"], "reason": r.get("reason")} for r in bot.locks()]
        return {"lock_count": len(rows), "locks": rows}

    @app.get(f"{pre}/locks", dependencies=[Depends(auth)])
    def locks():
        return _locks()

    @app.post(f"{pre}/locks", dependencies=steer)
    async def locks_add(request: Request):
        body = await request.json()
        for item in (body if isinstance(body, list) else [body]):
            try:
                until = datetime.fromisoformat(str(item["until"]).replace("Z", "+00:00"))
            except (KeyError, ValueError):
                raise RPCError("invalid lock: 'until' must be an ISO date with a timezone")
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            bot.lock_add(str(item.get("pair")), int(until.timestamp() * 1000), item.get("side") or "*", item.get("reason"))
        return _locks()

    @app.delete(f"{pre}/locks/{{lockid}}", dependencies=steer)
    def locks_delete(lockid: int):
        bot.lock_delete(lockid=lockid)
        return _locks()

    @app.post(f"{pre}/locks/delete", dependencies=steer)
    async def locks_delete_post(request: Request):
        body = await request.json()
        bot.lock_delete(lockid=body.get("lockid"), pair=body.get("pair"))
        return _locks()

    @app.get(f"{pre}/markets", dependencies=[Depends(auth)])
    def markets(base: str | None = None, quote: str | None = None):
        out = {}
        for pair in bot.config.get("whitelist", []):
            b, q = pair.split("/")[0], pair.split("/")[1].split(":")[0]
            out[pair] = {"symbol": pair, "base": b, "quote": q, "spot": False, "swap": True, "active": True}
        return {"markets": out, "exchange_id": bot.config.get("exchange", "binance")}

    @app.get(f"{pre}/plot_config", dependencies=[Depends(auth)])
    def plot_config():
        return bot.plot_config()

    @app.get(f"{pre}/strategy/{{strategy}}", dependencies=[Depends(auth)])
    def strategy(strategy: str):
        return {"strategy": bot.config.get("strategy", strategy), "timeframe": bot.config.get("timeframe", "4h"),
                "params": [], "code": bot.strategy_code()}

    def _pair_candles(pair: str, limit: int | None, columns: list[str] | None = None):
        cols, rows = bot.candles(pair, limit or 0)
        tf_min = bot.config.get("timeframe_min", 240)
        base = {"strategy": bot.config.get("strategy", ""), "pair": pair, "timeframe": bot.config.get("timeframe", "4h"),
                "timeframe_ms": tf_min * 60_000, "annotations": []}
        if not rows:
            return {**base, "columns": [], "all_columns": [], "data": [], "length": 0, "buy_signals": 0,
                    "sell_signals": 0, "enter_long_signals": 0, "exit_long_signals": 0, "enter_short_signals": 0,
                    "exit_short_signals": 0, "last_analyzed": datetime.fromtimestamp(0, tz=timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%S.%fZ"), "last_analyzed_ts": 0, "data_start_ts": 0, "data_start": "",
                    "data_stop": "", "data_stop_ts": 0}
        all_cols = list(cols)
        if columns:
            keep = [i for i, c in enumerate(cols) if c in ("date", "open", "high", "low", "close", "volume",
                                                           "enter_long", "exit_long", "enter_tag", "exit_tag")
                    or c in ("enter_short", "exit_short") or c in columns]
            cols = [cols[i] for i in keep]
            rows = [[r[i] for i in keep] for r in rows]
        i_date, i_close = cols.index("date"), cols.index("close")
        sig = [c for c in ("enter_long", "exit_long", "enter_short", "exit_short") if c in cols]
        idx = {c: cols.index(c) for c in sig}
        count = dict.fromkeys(("enter_long", "exit_long", "enter_short", "exit_short"), 0)
        out_rows = []
        for r in rows:
            ts = r[i_date]
            row = list(r)
            row[i_date] = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            row.append(ts)
            for c in sig:
                on = r[idx[c]] == 1
                count[c] += on
                row.append(r[i_close] if on else None)
            out_rows.append(row)
        n_el, n_xl = count["enter_long"], count["exit_long"]
        first_ts, last_ts = rows[0][i_date], rows[-1][i_date]

        def tz(ts):
            return datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
        return _clean({
            **base, "columns": cols + ["__date_ts"] + [f"_{c}_signal_close" for c in sig],
            "all_columns": all_cols, "data": out_rows, "length": len(out_rows),
            "buy_signals": n_el, "sell_signals": n_xl, "enter_long_signals": n_el, "exit_long_signals": n_xl,
            "enter_short_signals": count["enter_short"], "exit_short_signals": count["exit_short"],
            "last_analyzed": datetime.fromtimestamp(bot.last_process_ts, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ"),
            "last_analyzed_ts": int(bot.last_process_ts),
            "data_start_ts": first_ts, "data_start": tz(first_ts), "data_stop": tz(last_ts), "data_stop_ts": last_ts})

    @app.get(f"{pre}/pair_candles", dependencies=[Depends(auth)])
    def pair_candles(pair: str, timeframe: str, limit: int | None = None):
        return _pair_candles(pair, limit)

    @app.post(f"{pre}/pair_candles", dependencies=[Depends(auth)])
    async def pair_candles_post(request: Request):
        body = await request.json()
        return _pair_candles(body.get("pair"), body.get("limit"), body.get("columns"))

    # ------------------------------------------------------------ control
    def _status(text: str) -> dict:
        return {"status": text}

    @app.post(f"{pre}/start", dependencies=steer)
    def start():
        if bot.state == "running":
            return _status("already running")
        bot.set_state("running")
        return _status("starting trader ...")

    @app.post(f"{pre}/stop", dependencies=steer)
    def stop():
        if bot.state == "stopped":
            return _status("already stopped")
        bot.set_state("stopped")
        return _status("stopping trader ...")

    @app.post(f"{pre}/pause", dependencies=steer)
    @app.post(f"{pre}/stopentry", dependencies=steer)
    @app.post(f"{pre}/stopbuy", dependencies=steer)
    def pause():
        bot.set_state("paused")
        return _status("paused, no more entries will occur from now. Run /start to enable entries.")

    @app.post(f"{pre}/reload_config", dependencies=steer)
    def reload_config():
        return _status("Reloading config ...")

    # FreqUI still calls the legacy names /forcesell and /forcebuy
    @app.post(f"{pre}/forceexit", dependencies=steer)
    @app.post(f"{pre}/forcesell", dependencies=steer)
    async def forceexit(request: Request):
        body = await request.json()
        tid = body.get("tradeid")
        if bot.state == "stopped":
            raise RPCError("trader is not running")
        if str(tid) == "all":
            ids = [t["id"] for t in bot.ledger.trades(is_open=True)]
        else:
            try:
                ids = [int(tid)]
            except (TypeError, ValueError):
                raise RPCError("invalid argument")
        amount = body.get("amount")
        for i in ids:
            t = bot.ledger.trade(i)
            if t is None or not t["is_open"]:
                raise RPCError("invalid argument")
            if amount is not None and float(amount) > t["amount"] + 1e-12:
                raise RPCError(f"Remaining amount of {t['amount']} would be too small.")
            bot.force_exit(i, body.get("ordertype"), float(amount) if amount else None)
        return {"result": f"Created exit order for trade {tid}."}

    @app.post(f"{pre}/forceenter", dependencies=steer)
    @app.post(f"{pre}/forcebuy", dependencies=steer)
    async def forceenter(request: Request):
        if not bot.config.get("force_entry_enable"):
            raise RPCError("Force_entry not enabled.")
        if bot.state != "running":
            raise RPCError("trader is not running")
        body = await request.json()
        pair = body.get("pair")
        if pair not in bot.config.get("whitelist_all", bot.config.get("whitelist", [])):
            raise RPCError(f"Symbol does not exist or market is not active: {pair}")
        side = str(body.get("side") or "long").lower()
        if side == "short" and not bot.config.get("short_allowed"):
            raise RPCError("Short entries are not enabled for this strategy.")
        existing = [t for t in bot.ledger.trades(is_open=True) if t["pair"] == pair]
        if existing:
            raise RPCError(f"position for {pair} already open - id: {existing[0]['id']}")
        if pair in bot.pending_entries:
            raise RPCError(f"an entry order for {pair} is already being placed")
        stake = body.get("stakeamount")
        bot.force_enter(pair, body.get("entry_tag") or "force_entry", float(stake) if stake else None, side)
        return _status(f"Entry order for {pair} created.")

    @app.post(f"{pre}/trades/{{tradeid}}/reload", dependencies=[Depends(auth)])
    def reload_trade(tradeid: int):
        t = bot.ledger.trade(tradeid)
        if t is None:
            raise RPCError(f"Could not find trade with id {tradeid}.")
        return _clean(shapes.trade(t, extended=True))      # the ledger is already current: nothing to re-read

    @app.delete(f"{pre}/trades/{{tradeid}}/open-order", dependencies=steer)
    def cancel_open_order(tradeid: int):
        t = bot.ledger.trade(tradeid)
        if t is None or not bot.ledger.open_orders(tradeid):
            raise RPCError("No open order for trade_id.")
        bot.cancel_open_order(tradeid)
        return _clean(shapes.trade(bot.ledger.trade(tradeid) or t, extended=True))

    @app.delete(f"{pre}/trades/{{tradeid}}", dependencies=steer)
    def delete_trade(tradeid: int):
        t = bot.ledger.trade(tradeid)
        if t is None:
            raise RPCError("invalid argument")
        n_open = len(bot.ledger.open_orders(tradeid))
        bot.delete_trade(tradeid)
        return {"cancel_order_count": n_open, "result": "success", "trade_id": tradeid,
                "result_msg": f"Deleted trade {tradeid}. Closed {n_open} open orders."}

    # ----------------------------------------------------------- websocket
    @app.websocket(f"{pre}/message/ws")
    async def message_ws(ws: WebSocket, token: str | None = Query(default=None)):
        ok = bool(token) and ((ws_token and hmac.compare_digest(token, ws_token))
                              or (_jwt_decode(token, jwt_secret) or {}).get("type") == "access")
        if not ok:
            await ws.close(code=1008)
            return
        await ws.accept()
        try:
            while True:
                await ws.receive_text()        # subscriptions are accepted; pushes come with the live node
        except WebSocketDisconnect:
            return

    # ------------------------------------------------------------- FreqUI
    if ui_dir and Path(ui_dir, "index.html").is_file():
        root = Path(ui_dir).resolve()

        @app.get("/{rest_of_path:path}", include_in_schema=False)
        def ui(rest_of_path: str):
            if rest_of_path.startswith("api"):
                raise HTTPException(status_code=404, detail="Not Found")
            target = (root / rest_of_path).resolve()
            if rest_of_path and target.is_file() and root in target.parents:
                media = "application/javascript" if target.suffix in (".js", ".mjs") else None
                return FileResponse(target, media_type=media)
            return FileResponse(root / "index.html")

    @app.exception_handler(RPCError)
    async def rpc_error(request: Request, exc: RPCError):
        return JSONResponse(status_code=502, content={"error": f"Error querying {request.url.path}: {exc.message}"})

    @app.exception_handler(NotImplementedError)
    async def not_impl(_request: Request, _exc: NotImplementedError):
        return JSONResponse(status_code=502, content={"error": "Not supported on this engine yet."})

    return app
