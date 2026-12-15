"""
The state shared by a trading engine and the freqtrade-compatible API.

`Bridge` owns the trade ledger and everything the API reads besides it: instrument/pair names, last
prices, analysed candles, log lines, the bot state, the blacklist and pair locks, and the queue of
commands coming from the UI.  It imports nothing from any engine; `ftbridge.nautilus.StrategyLink`
feeds it from a NautilusTrader strategy, and another engine could feed it the same way.

Threading: the engine thread writes, API worker threads read and queue commands.  The ledger has its
own lock; the in-memory structures here are guarded by `_mutex`.
"""
from __future__ import annotations

import json
import queue
import re
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .ledger import TradeLedger

_TF_MIN = {"m": 1, "h": 60, "d": 1440, "w": 10080}
BASE_COLUMNS = ["date", "open", "high", "low", "close", "volume"]


def timeframe_minutes(timeframe: str) -> int:
    """'5m' -> 5, '4h' -> 240, '1d' -> 1440 (freqtrade notation)."""
    m = re.fullmatch(r"(\d+)([mhdw])", timeframe.strip())
    if not m:
        raise ValueError(f"unsupported timeframe {timeframe!r}")
    return int(m.group(1)) * _TF_MIN[m.group(2)]


@dataclass
class BridgeConfig:
    """What the API reports about the bot. Only bookkeeping fields change behaviour (see comments)."""
    bot_name: str = "bot"
    strategy: str = "Strategy"
    strategy_version: str | None = None
    timeframe: str = "1h"
    stake_currency: str = "USDT"
    stake_amount: float | str = "unlimited"      # shown in the UI; default stake of a manual entry
    max_open_trades: int = 1                     # 'unlimited' stake = wallet * ratio / max_open_trades
    dry_run: bool = True
    dry_run_wallet: float = 1000.0               # starting capital the balance and profit ratios refer to
    tradable_balance_ratio: float = 0.99
    fee: float = 0.0005                          # used for the unrealised profit of open trades
    exchange: str = "binance"
    trading_mode: str = "futures"
    margin_mode: str = "isolated"
    stoploss: float = -0.99                      # display only: the bridge places no stops
    short_allowed: bool = False
    force_entry_enable: bool = False             # allow manual entries from the UI
    plot_config: dict = field(default_factory=dict)
    strategy_file: str | None = None             # shown on the UI's strategy page
    max_candles: int = 1500                      # analysed candles kept per pair for the chart


class Bridge:
    def __init__(self, ledger: TradeLedger | None = None, config: BridgeConfig | dict | None = None) -> None:
        self.ledger = ledger or TradeLedger()
        cfg = asdict(config) if isinstance(config, BridgeConfig) else dict(config or asdict(BridgeConfig()))
        for key, value in asdict(BridgeConfig()).items():
            cfg.setdefault(key, value)
        cfg["timeframe_min"] = timeframe_minutes(cfg["timeframe"])
        cfg.setdefault("whitelist", [])
        cfg.setdefault("whitelist_all", list(cfg["whitelist"]))
        cfg.setdefault("price_decimals", {})
        self.config = cfg
        self.state = "running"                     # running | paused | stopped
        self.start_ts = time.time()
        self.last_process_ts = time.time()
        self.commands: "queue.Queue[tuple]" = queue.Queue()
        self.pending_entries: set = set()
        self._mutex = threading.Lock()
        self._pairs: dict = {}                     # instrument id -> pair
        self._instruments: dict = {}               # pair -> instrument id
        self._meta: dict = {}                      # instrument id -> (amount step, price step)
        self._frames: dict = {}                    # pair -> deque of row dicts
        self._columns: dict = {}                   # pair -> indicator column names in first-seen order
        self._prices: dict = {}
        self._logs: deque = deque(maxlen=500)
        self.ledger.setdefault("bot_start_time", self.start_ts)
        self._apply_whitelist()
        self.log("ftbridge", "INFO", "bridge started")

    # ---------------------------------------------------------- instruments
    def register_instrument(self, instrument_id: str, pair: str, *, amount_step: float | None = None,
                            price_step: float | None = None, price_decimals: int = 8) -> None:
        """Tell the bridge which freqtrade-style pair name an engine instrument goes by."""
        self._pairs[instrument_id] = pair
        self._instruments[pair] = instrument_id
        self._meta[instrument_id] = (amount_step, price_step)
        self.config["price_decimals"][pair] = price_decimals
        if pair not in self.config["whitelist_all"]:
            self.config["whitelist_all"].append(pair)
        self._apply_whitelist()

    def pair(self, instrument_id: str) -> str:
        return self._pairs.get(instrument_id, instrument_id)

    def instrument(self, pair: str) -> str | None:
        return self._instruments.get(pair)

    # ------------------------------------------------------- engine -> ledger
    def order_submitted(self, *, instrument_id: str, order_id: str, side: str, amount: float, price: float | None,
                        tag: str | None, ts_ms: int, order_type: str = "market", is_short: bool = False,
                        leverage: float = 1.0) -> int:
        amount_step, price_step = self._meta.get(instrument_id, (None, None))
        trade_id = self.ledger.order_submitted(
            instrument=instrument_id, pair=self.pair(instrument_id), strategy=self.config["strategy"],
            order_id=order_id, side=side, amount=amount, price=price, order_type=order_type, tag=tag, ts_ms=ts_ms,
            is_short=is_short, leverage=leverage, fee_rate=float(self.config["fee"]),
            amount_precision=amount_step, price_precision=price_step)
        self.log("ftbridge.orders", "INFO", f"{side} {self.pair(instrument_id)} {amount} @ {price} ({tag})")
        return trade_id

    def order_filled(self, *, order_id: str, instrument_id: str, qty: float, price: float, fee: float, ts_ms: int):
        self._prices[self.pair(instrument_id)] = price
        return self.ledger.order_filled(order_id=order_id, qty=qty, price=price, fee_cost=fee, ts_ms=ts_ms)

    def order_canceled(self, order_id: str) -> None:
        self.ledger.order_canceled(order_id)

    def funding(self, instrument_id: str, amount: float) -> None:
        self.ledger.funding(instrument_id, amount)

    def set_funding(self, instrument_id: str, total: float) -> None:
        self.ledger.set_funding(instrument_id, total)

    def import_trade(self, ext_id: str, *, instrument_id: str, entries, exits=(), **trade) -> int:
        """`TradeLedger.import_trade` for an instrument the bridge knows: the pair, the strategy, the fee rate (unless
        given) and the precisions come from the bridge, as for the engine's own orders."""
        amount_step, price_step = self._meta.get(instrument_id, (None, None))
        trade.setdefault("fee_rate", float(self.config["fee"]))
        return self.ledger.import_trade(ext_id, instrument=instrument_id, pair=self.pair(instrument_id),
                                        strategy=self.config["strategy"], entries=entries, exits=exits,
                                        amount_precision=amount_step, price_precision=price_step, **trade)

    def price(self, instrument_id: str, price: float) -> None:
        self._prices[self.pair(instrument_id)] = price

    def record_candle(self, instrument_id: str, open_time_ms: int, open_: float, high: float, low: float,
                      close: float, volume: float, indicators: dict | None = None, *, enter_long: bool = False,
                      exit_long: bool = False, enter_short: bool = False, exit_short: bool = False,
                      enter_tag: str = "", exit_tag: str = "") -> None:
        """One analysed candle for the UI chart: OHLCV, the strategy's indicator values and its signals."""
        pair = self.pair(instrument_id)
        row = {"date": int(open_time_ms), "open": open_, "high": high, "low": low, "close": close, "volume": volume,
               "enter_tag": enter_tag or "", "enter_long": 1.0 if enter_long else None,
               "exit_tag": exit_tag or "", "exit_long": 1.0 if exit_long else None,
               "enter_short": 1.0 if enter_short else None, "exit_short": 1.0 if exit_short else None}
        with self._mutex:
            cols = self._columns.setdefault(pair, [])
            for name, value in (indicators or {}).items():
                if name not in cols and name not in row:
                    cols.append(name)
                row[name] = value
            frame = self._frames.setdefault(pair, deque(maxlen=int(self.config["max_candles"])))
            if frame and frame[-1]["date"] == row["date"]:
                frame[-1] = row                     # the same candle analysed again
            else:
                frame.append(row)
        self._prices[pair] = close
        if self.ledger.open_trade_for(instrument_id) is not None:
            self.ledger.mark(instrument_id, low)
            self.ledger.mark(instrument_id, high)
        self.last_process_ts = time.time()

    def log(self, name: str, level: str, message: str) -> None:
        now = time.time()
        with self._mutex:
            self._logs.append([time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now)), now * 1000, name, level, message])

    # --------------------------------------------------------- API-side reads
    def last_price(self, pair: str):
        return self._prices.get(pair)

    def candles(self, pair: str, limit: int = 0):
        """(columns, rows) in freqtrade's pair_candles layout; `date` stays in milliseconds here."""
        with self._mutex:
            rows = list(self._frames.get(pair, ()))
            extra = list(self._columns.get(pair, ()))
        if limit:
            rows = rows[-limit:]
        signals = ["enter_tag", "enter_long", "exit_tag", "exit_long"]
        if self.config.get("short_allowed"):
            signals += ["enter_short", "exit_short"]
        cols = BASE_COLUMNS + extra + signals
        return cols, [[r.get(c) for c in cols] for r in rows]

    def plot_config(self) -> dict:
        return self.config.get("plot_config") or {}

    def strategy_code(self) -> str:
        path = self.config.get("strategy_file")
        try:
            return Path(path).read_text() if path else ""
        except OSError:
            return ""

    def logs(self, limit: int):
        with self._mutex:
            return list(self._logs)[-limit:]

    def wallet(self) -> dict:
        """freqtrade-style dry-run accounting: realised wallet, stakes tied in open trades, what is free."""
        start = float(self.config["dry_run_wallet"])
        ratio = float(self.config["tradable_balance_ratio"])
        closed = sum(t["close_profit_abs"] or 0.0 for t in self.ledger.trades(is_open=False))
        opens = self.ledger.trades(is_open=True)
        tied = sum(t["stake_amount"] for t in opens)
        total = start + closed
        free = total - tied
        return {"start": start, "ratio": ratio, "closed": closed, "tied": tied, "total": total, "free": free,
                "available": max(0.0, min(total * ratio - tied, free)), "open": opens}

    # ------------------------------------------------- blacklist and pair locks
    def blacklist(self) -> list:
        return json.loads(self.ledger.get("blacklist", "[]") or "[]")

    def blacklist_expanded(self) -> list:
        out = []
        for pair in self.config["whitelist_all"]:
            for pattern in self.blacklist():
                try:
                    hit = pattern == pair or re.fullmatch(pattern, pair) is not None
                except re.error:
                    hit = pattern == pair
                if hit:
                    out.append(pair)
                    break
        return out

    def blacklist_add(self, pairs: list) -> dict:
        current, errors = self.blacklist(), {}
        for pair in pairs:
            if pair in current:
                errors[pair] = {"error_msg": f"Pair {pair} already in pairlist."}
                continue
            try:
                re.compile(pair)
            except re.error:
                errors[pair] = {"error_msg": f"Pair {pair} is not a valid wildcard."}
                continue
            current.append(pair)
        self.ledger.set("blacklist", json.dumps(current))
        self._apply_whitelist()
        return errors

    def blacklist_remove(self, pairs: list) -> dict:
        current, errors = self.blacklist(), {}
        for pair in pairs:
            if pair in current:
                current.remove(pair)
            else:
                errors[pair] = {"error_msg": f"Pair {pair} is not in the current blacklist."}
        self.ledger.set("blacklist", json.dumps(current))
        self._apply_whitelist()
        return errors

    def _apply_whitelist(self) -> None:
        blocked = set(self.blacklist_expanded())
        self.config["whitelist"] = [p for p in self.config["whitelist_all"] if p not in blocked]

    def locks(self, active_only: bool = True) -> list:
        rows = json.loads(self.ledger.get("locks", "[]") or "[]")
        now = time.time() * 1000
        for r in rows:
            r["active"] = bool(r.get("active", True)) and r["until"] > now
        return [r for r in rows if r["active"]] if active_only else rows

    def lock_add(self, pair: str, until_ms: int, side: str = "*", reason: str | None = None) -> None:
        rows = self.locks(active_only=False)
        rows.append({"id": max([r["id"] for r in rows], default=0) + 1, "pair": pair, "side": side or "*",
                     "reason": reason, "time": int(time.time() * 1000), "until": int(until_ms), "active": True})
        self.ledger.set("locks", json.dumps(rows))

    def lock_delete(self, lockid: int | None = None, pair: str | None = None) -> None:
        rows = self.locks(active_only=False)
        for r in rows:
            if (lockid is not None and r["id"] == lockid) or (pair is not None and r["pair"] == pair):
                r["active"] = False
        self.ledger.set("locks", json.dumps(rows))

    def entry_blocked(self, pair: str, side: str = "long") -> str | None:
        """Why a signal entry into the pair is not allowed right now, or None."""
        if self.state != "running":
            return f"bot is {self.state}"
        if pair in self.blacklist_expanded():
            return "blacklisted"
        for r in self.locks():
            if r["pair"] in (pair, "*") and r["side"] in ("*", side):
                return f"locked ({r.get('reason') or 'no reason'})"
        return None

    # ------------------------------------------------------ API-side commands
    def force_exit(self, trade_id: int, ordertype, amount) -> None:
        self.commands.put(("force_exit", trade_id, amount))

    def force_enter(self, pair: str, tag: str, stake: float | None = None, side: str = "long") -> None:
        self.pending_entries.add(pair)                     # until the engine thread has acted on it
        self.commands.put(("force_enter", pair, tag, stake, side))

    def cancel_open_order(self, trade_id: int) -> None:
        self.commands.put(("cancel_open_order", trade_id))

    def delete_trade(self, trade_id: int) -> None:
        t = self.ledger.trade(trade_id)
        if t is not None and t["is_open"]:
            self.commands.put(("delete_trade", trade_id))      # the engine has to flatten the position first
        else:
            self.ledger.delete_trade(trade_id)
            self.log("ftbridge", "INFO", f"deleted closed trade {trade_id}")

    def set_state(self, state: str) -> None:
        self.state = state
        self.log("ftbridge", "INFO", f"state -> {state}")
