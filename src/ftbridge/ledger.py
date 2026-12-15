"""
Trade ledger in freqtrade terms, fed by order submissions, fills and funding payments, or by whole trades imported
from another book (`import_trade`).

One "trade" = one open-to-flat cycle of a position in one pair, exactly like a freqtrade Trade with
its list of orders.  Trade ids are autoincrement integers that survive restarts and are never reused
(API clients key everything on trade_id).  No engine imports here.
"""
from __future__ import annotations

import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  instrument TEXT NOT NULL, pair TEXT NOT NULL, strategy TEXT NOT NULL,
  is_open INTEGER NOT NULL DEFAULT 1, is_short INTEGER NOT NULL DEFAULT 0,
  enter_tag TEXT, exit_reason TEXT,
  open_ts INTEGER, open_fill_ts INTEGER, close_ts INTEGER,
  open_rate REAL DEFAULT 0, open_rate_requested REAL, close_rate REAL, close_rate_requested REAL,
  amount REAL DEFAULT 0, amount_requested REAL DEFAULT 0,
  stake_amount REAL DEFAULT 0, max_stake_amount REAL DEFAULT 0,
  entry_cost REAL DEFAULT 0, exit_cost REAL DEFAULT 0, exit_amount REAL DEFAULT 0,
  fee_rate REAL DEFAULT 0, fee_open_cost REAL DEFAULT 0, fee_close_cost REAL DEFAULT 0,
  funding_fees REAL DEFAULT 0, leverage REAL DEFAULT 1,
  min_rate REAL, max_rate REAL,
  close_profit REAL, close_profit_abs REAL,
  n_entries INTEGER DEFAULT 0, n_exits INTEGER DEFAULT 0,
  amount_precision REAL, price_precision REAL,
  ext_id TEXT
);
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trade_id INTEGER NOT NULL, order_id TEXT NOT NULL UNIQUE,
  side TEXT NOT NULL, is_entry INTEGER NOT NULL, order_type TEXT NOT NULL, tag TEXT,
  status TEXT NOT NULL DEFAULT 'open',
  amount REAL NOT NULL, price REAL, filled REAL DEFAULT 0, average REAL, cost REAL DEFAULT 0,
  fee_cost REAL DEFAULT 0, ts INTEGER, filled_ts INTEGER
);
CREATE INDEX IF NOT EXISTS orders_trade ON orders(trade_id);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""


class TradeLedger:
    def __init__(self, path: str = ":memory:") -> None:
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.executescript(SCHEMA)
            # a ledger written before `import_trade` existed has no ext_id yet
            if "ext_id" not in {r["name"] for r in self._db.execute("PRAGMA table_info(trades)")}:
                self._db.execute("ALTER TABLE trades ADD COLUMN ext_id TEXT")
            self._db.execute("CREATE UNIQUE INDEX IF NOT EXISTS trades_ext_id ON trades(ext_id)")
            self._db.commit()

    # ------------------------------------------------------------- key/value
    def get(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set(self, key: str, value: object) -> None:
        with self._lock:
            self._db.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (key, str(value)))
            self._db.commit()

    def setdefault(self, key: str, value: object) -> str:
        cur = self.get(key)
        if cur is None:
            self.set(key, value)
            return str(value)
        return cur

    # ---------------------------------------------------------------- writes
    def order_submitted(self, *, instrument: str, pair: str, strategy: str, order_id: str, side: str,
                        amount: float, price: float | None, order_type: str, tag: str | None, ts_ms: int,
                        is_short: bool = False, leverage: float = 1.0, fee_rate: float = 0.0,
                        amount_precision: float | None = None, price_precision: float | None = None) -> int:
        """Register a submitted order; opens a new trade when the pair has none. Returns the trade id."""
        with self._lock:
            trade = self._db.execute("SELECT * FROM trades WHERE instrument=? AND is_open=1", (instrument,)).fetchone()
            entry_side = "sell" if (trade["is_short"] if trade else is_short) else "buy"
            is_entry = side == entry_side
            if trade is None:
                cur = self._db.execute(
                    "INSERT INTO trades(instrument,pair,strategy,is_short,enter_tag,open_ts,open_rate_requested,"
                    "amount_requested,leverage,fee_rate,amount_precision,price_precision) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (instrument, pair, strategy, int(is_short), tag, ts_ms, price, amount, leverage, fee_rate,
                     amount_precision, price_precision))
                trade_id = cur.lastrowid
                is_entry = True
            else:
                trade_id = trade["id"]
                if not is_entry:
                    self._db.execute("UPDATE trades SET exit_reason=?, close_rate_requested=? WHERE id=?",
                                     (tag, price, trade_id))
            self._db.execute(
                "INSERT INTO orders(trade_id,order_id,side,is_entry,order_type,tag,amount,price,ts) VALUES(?,?,?,?,?,?,?,?,?)",
                (trade_id, order_id, side, int(is_entry), order_type, tag, amount, price, ts_ms))
            self._db.commit()
            return int(trade_id)

    def order_filled(self, *, order_id: str, qty: float, price: float, fee_cost: float, ts_ms: int) -> int | None:
        """Apply a (partial) fill. Returns the trade id, or None for an order the ledger does not know."""
        with self._lock:
            o = self._db.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if o is None:
                return None
            trade_id = self._apply_fill(o, qty, price, fee_cost, ts_ms)
            self._db.commit()
            return trade_id

    def _apply_fill(self, o, qty: float, price: float, fee_cost: float, ts_ms: int) -> int:
        """A fill of order row `o` on its order and its trade; the caller holds the lock and commits."""
        filled = o["filled"] + qty
        cost = o["cost"] + qty * price
        status = "closed" if filled >= o["amount"] - 1e-12 else "open"
        self._db.execute("UPDATE orders SET filled=?, cost=?, average=?, fee_cost=fee_cost+?, status=?, filled_ts=? WHERE id=?",
                         (filled, cost, cost / filled, fee_cost, status, ts_ms, o["id"]))
        t = self._db.execute("SELECT * FROM trades WHERE id=?", (o["trade_id"],)).fetchone()
        lev = t["leverage"] or 1.0
        if o["is_entry"]:
            entry_cost = t["entry_cost"] + qty * price
            amount = t["amount"] + qty
            entered = (t["amount"] + t["exit_amount"]) + qty          # everything ever bought
            open_rate = entry_cost / entered
            stake = t["stake_amount"] + qty * price / lev
            self._db.execute(
                "UPDATE trades SET entry_cost=?, amount=?, open_rate=?, stake_amount=?, max_stake_amount=?,"
                " fee_open_cost=fee_open_cost+?, open_fill_ts=COALESCE(open_fill_ts,?),"
                " n_entries=n_entries+?, min_rate=MIN(COALESCE(min_rate,?),?), max_rate=MAX(COALESCE(max_rate,?),?) WHERE id=?",
                (entry_cost, amount, open_rate, stake, max(t["max_stake_amount"], stake), fee_cost, ts_ms,
                 1 if status == "closed" else 0, price, price, price, price, t["id"]))
        else:
            amount = t["amount"] - qty
            exit_cost = t["exit_cost"] + qty * price
            exit_amount = t["exit_amount"] + qty
            self._db.execute(
                "UPDATE trades SET exit_cost=?, exit_amount=?, amount=?, fee_close_cost=fee_close_cost+?,"
                " n_exits=n_exits+?, min_rate=MIN(COALESCE(min_rate,?),?), max_rate=MAX(COALESCE(max_rate,?),?) WHERE id=?",
                (exit_cost, exit_amount, amount, fee_cost, 1 if status == "closed" else 0, price, price, price, price, t["id"]))
            if amount > 1e-12:
                self._db.execute("UPDATE trades SET stake_amount=? WHERE id=?",
                                 (amount * (t["open_rate"] or 0.0) / lev, t["id"]))
            if amount <= 1e-12:
                t2 = self._db.execute("SELECT * FROM trades WHERE id=?", (t["id"],)).fetchone()
                profit_abs, ratio = self._profit(t2, t2["exit_cost"], t2["fee_close_cost"])
                self._db.execute(
                    "UPDATE trades SET is_open=0, amount=?, close_ts=?, close_rate=?, close_profit_abs=?, close_profit=?,"
                    " stake_amount=? WHERE id=?",
                    (exit_amount, ts_ms, exit_cost / exit_amount, profit_abs, ratio, t2["entry_cost"] / lev, t["id"]))
        return int(t["id"])

    def order_canceled(self, order_id: str, status: str = "canceled") -> None:
        with self._lock:
            o = self._db.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if o is None or o["status"] != "open":
                return
            self._db.execute("UPDATE orders SET status=? WHERE id=?", (status, o["id"]))
            # an entry order that never filled leaves an empty trade behind: drop it, as freqtrade does
            t = self._db.execute("SELECT * FROM trades WHERE id=?", (o["trade_id"],)).fetchone()
            if t["is_open"] and t["amount"] <= 1e-12 and t["exit_amount"] <= 1e-12:
                live = self._db.execute("SELECT COUNT(*) c FROM orders WHERE trade_id=? AND status='open'", (t["id"],)).fetchone()["c"]
                if live == 0:
                    self._db.execute("DELETE FROM orders WHERE trade_id=?", (t["id"],))
                    self._db.execute("DELETE FROM trades WHERE id=?", (t["id"],))
            self._db.commit()

    def delete_trade(self, trade_id: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM orders WHERE trade_id=?", (trade_id,))
            self._db.execute("DELETE FROM trades WHERE id=?", (trade_id,))
            self._db.commit()

    def funding(self, instrument: str, amount: float) -> None:
        """Funding cash flow in quote currency (negative = paid) booked on the pair's open trade."""
        with self._lock:
            self._db.execute("UPDATE trades SET funding_fees=funding_fees+? WHERE instrument=? AND is_open=1", (amount, instrument))
            self._db.commit()

    def set_funding(self, instrument: str, total: float) -> None:
        """Funding of the pair's open trade as a running total (the engine keeps it on the position)."""
        with self._lock:
            self._db.execute("UPDATE trades SET funding_fees=? WHERE instrument=? AND is_open=1", (total, instrument))
            self._db.commit()

    def mark(self, instrument: str, price: float) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE trades SET min_rate=MIN(COALESCE(min_rate,?),?), max_rate=MAX(COALESCE(max_rate,?),?)"
                " WHERE instrument=? AND is_open=1", (price, price, price, price, instrument))
            self._db.commit()

    # --------------------------------------------------------------- imports
    def import_trade(self, ext_id: str, *, instrument: str, pair: str, strategy: str, entries, exits=(),
                     is_short: bool = False, leverage: float = 1.0, fee_rate: float = 0.0,
                     enter_tag: str | None = None, exit_reason: str | None = None, funding_fees: float = 0.0,
                     open_rate: float | None = None, close_profit_abs: float | None = None,
                     close_profit: float | None = None, amount_precision: float | None = None,
                     price_precision: float | None = None) -> int:
        """Book a whole trade that another book keeps (a bot's own records, another engine's database), and book it
        again whenever it changes there: `ext_id` is its key in that book. The first import gives the trade a new id;
        each later one with the same `ext_id` replaces the trade's orders and figures and keeps that id.

        `entries` and `exits` are its filled orders, oldest first, each `(ts_ms, price, amount)` or
        `(ts_ms, price, amount, fee_cost)`; without a fee cost it is `amount * price * fee_rate`. The trade closes
        when the exits add up to the entries; until then it is open (partial exits included). Everything is computed
        as for orders booked one by one, except what the other book states itself:
          - `open_rate`: the open rate shown (its average entry, say); the profit arithmetic keeps the ledger's own;
          - `close_profit_abs`, `close_profit`: a closed trade's profit, reported as given.

        As with the engine's orders, an instrument has at most one open trade: import a book's trades oldest first, so
        that one closed there is closed here before the next one opens. An imported trade's orders are all the book's:
        importing it again drops anything else booked on it. Returns the trade id.
        """
        entries = [self._import_fill(f, fee_rate) for f in entries]
        exits = [self._import_fill(f, fee_rate) for f in exits]
        if not entries:
            raise ValueError(f"trade {ext_id!r}: no entry")
        # what is held after each fill, added up as the fills below will add it up
        held = 0.0
        for f in entries:
            held += f[2]
        slack = max(1e-12, held * 1e-9)
        for f in exits[:-1]:
            held -= f[2]
            if held <= slack:
                raise ValueError(f"trade {ext_id!r}: closed before its last exit")
        stays_open = True
        if exits:
            last = exits[-1]
            if last[2] > held + slack:
                raise ValueError(f"trade {ext_id!r}: its exits sell more than its entries bought")
            if last[2] >= held - slack:     # the last exit closes it: make it close exactly, whatever the rounding
                exits[-1] = (last[0], last[1], held, last[3])
                stays_open = False
        entry_side, exit_side = ("sell", "buy") if is_short else ("buy", "sell")
        with self._lock:
            old = self._db.execute("SELECT id FROM trades WHERE ext_id=?", (ext_id,)).fetchone()
            if stays_open:
                other = self._db.execute("SELECT id FROM trades WHERE instrument=? AND is_open=1 AND ext_id IS NOT ?",
                                         (instrument, ext_id)).fetchone()
                if other is not None:
                    raise ValueError(f"trade {ext_id!r}: {pair} has an open trade already (id {other['id']})")
            try:
                if old is not None:
                    self._db.execute("DELETE FROM orders WHERE trade_id=?", (old["id"],))
                    self._db.execute("DELETE FROM trades WHERE id=?", (old["id"],))
                first = entries[0]
                cur = self._db.execute(
                    "INSERT INTO trades(id,ext_id,instrument,pair,strategy,is_short,enter_tag,exit_reason,open_ts,"
                    "open_rate_requested,close_rate_requested,amount_requested,leverage,fee_rate,funding_fees,"
                    "amount_precision,price_precision) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (old["id"] if old is not None else None, ext_id, instrument, pair, strategy, int(is_short),
                     enter_tag, exit_reason, first[0], first[1], exits[-1][1] if exits else None, first[2],
                     leverage, fee_rate, funding_fees, amount_precision, price_precision))
                trade_id = int(cur.lastrowid)
                for kind, side, fills, tag in (("entry", entry_side, entries, enter_tag),
                                               ("exit", exit_side, exits, exit_reason)):
                    for i, (ts_ms, price, amount, fee_cost) in enumerate(fills):
                        order_id = f"import:{ext_id}:{kind}:{i}"
                        self._db.execute(
                            "INSERT INTO orders(trade_id,order_id,side,is_entry,order_type,tag,amount,price,ts)"
                            " VALUES(?,?,?,?,?,?,?,?,?)",
                            (trade_id, order_id, side, int(kind == "entry"), "market", tag, amount, price, ts_ms))
                        o = self._db.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
                        self._apply_fill(o, amount, price, fee_cost, ts_ms)
                if open_rate is not None:
                    self._db.execute("UPDATE trades SET open_rate=? WHERE id=?", (open_rate, trade_id))
                if not stays_open:
                    self._db.execute(
                        "UPDATE trades SET close_profit_abs=COALESCE(?,close_profit_abs),"
                        " close_profit=COALESCE(?,close_profit) WHERE id=?", (close_profit_abs, close_profit, trade_id))
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
        return trade_id

    @staticmethod
    def _import_fill(fill, fee_rate: float) -> tuple[int, float, float, float]:
        ts_ms, price, amount = int(fill[0]), float(fill[1]), float(fill[2])
        if price <= 0 or amount <= 0:
            raise ValueError(f"a fill needs a positive price and amount: {fill!r}")
        fee_cost = float(fill[3]) if len(fill) > 3 else amount * price * fee_rate
        return ts_ms, price, amount, fee_cost

    # ----------------------------------------------------------------- reads
    @staticmethod
    def _profit(t, exit_cost: float, fee_close: float) -> tuple[float, float]:
        """freqtrade futures formulas: profit after both fees and funding, ratio on the open trade value."""
        lev = t["leverage"] or 1.0
        if t["is_short"]:
            open_value = t["entry_cost"] - t["fee_open_cost"]
            close_value = exit_cost + fee_close - t["funding_fees"]
            profit = open_value - close_value
            ratio = (1 - close_value / open_value) * lev if close_value else 0.0
        else:
            open_value = t["entry_cost"] + t["fee_open_cost"]
            close_value = exit_cost - fee_close + t["funding_fees"]
            profit = close_value - open_value
            ratio = (close_value / open_value - 1) * lev if open_value else 0.0
        return profit, ratio

    def open_profit(self, t, rate: float) -> tuple[float, float]:
        """Unrealised profit of an open trade at `rate`, exit fee assumed at the trade's fee rate."""
        exit_cost = t["exit_cost"] + t["amount"] * rate
        fee_close = t["fee_close_cost"] + t["amount"] * rate * (t["fee_rate"] or 0.0)
        return self._profit(t, exit_cost, fee_close)

    def trades(self, is_open: bool | None = None) -> list:
        q = "SELECT * FROM trades"
        if is_open is not None:
            q += f" WHERE is_open={int(is_open)}"
        with self._lock:
            return self._db.execute(q + " ORDER BY id").fetchall()

    def trade(self, trade_id: int):
        with self._lock:
            return self._db.execute("SELECT * FROM trades WHERE id=?", (trade_id,)).fetchone()

    def open_trade_for(self, instrument: str):
        with self._lock:
            return self._db.execute("SELECT * FROM trades WHERE instrument=? AND is_open=1", (instrument,)).fetchone()

    def orders(self, trade_id: int | None = None) -> list:
        with self._lock:
            if trade_id is None:
                return self._db.execute("SELECT * FROM orders ORDER BY id").fetchall()
            return self._db.execute("SELECT * FROM orders WHERE trade_id=? ORDER BY id", (trade_id,)).fetchall()

    def open_orders(self, trade_id: int) -> list:
        with self._lock:
            return self._db.execute("SELECT * FROM orders WHERE trade_id=? AND status='open' ORDER BY id", (trade_id,)).fetchall()
