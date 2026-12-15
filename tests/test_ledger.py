import pytest

from ftbridge import TradeLedger


def submit(led, order_id, side, amount, price, ts=1, **kw):
    return led.order_submitted(instrument="X-PERP.SIM", pair="X/USDT:USDT", strategy="s", order_id=order_id, side=side,
                               amount=amount, price=price, order_type="market", tag=kw.pop("tag", "t"), ts_ms=ts, **kw)


def test_long_round_trip_with_fees_and_funding():
    led = TradeLedger()
    tid = submit(led, "a", "buy", 2, 100.0, fee_rate=0.001)
    led.order_filled(order_id="a", qty=2, price=100.0, fee_cost=0.2, ts_ms=2)
    led.funding("X-PERP.SIM", -0.5)
    assert submit(led, "b", "sell", 2, 110.0, tag="exit") == tid
    led.order_filled(order_id="b", qty=2, price=110.0, fee_cost=0.22, ts_ms=3)
    t = led.trade(tid)
    assert not t["is_open"] and t["exit_reason"] == "exit"
    assert t["close_profit_abs"] == pytest.approx(20 - 0.2 - 0.22 - 0.5)
    assert t["close_profit"] == pytest.approx((220 - 0.22 - 0.5) / 200.2 - 1)


def test_short_trade():
    led = TradeLedger()
    tid = submit(led, "a", "sell", 1, 100.0, is_short=True)
    led.order_filled(order_id="a", qty=1, price=100.0, fee_cost=0.05, ts_ms=2)
    submit(led, "b", "buy", 1, 90.0)
    led.order_filled(order_id="b", qty=1, price=90.0, fee_cost=0.045, ts_ms=3)
    assert led.trade(tid)["close_profit_abs"] == pytest.approx(10 - 0.05 - 0.045)


def test_scale_in_and_partial_exit():
    led = TradeLedger()
    tid = submit(led, "a", "buy", 1, 100.0)
    led.order_filled(order_id="a", qty=1, price=100.0, fee_cost=0, ts_ms=2)
    submit(led, "b", "buy", 1, 80.0)
    led.order_filled(order_id="b", qty=1, price=80.0, fee_cost=0, ts_ms=3)
    t = led.trade(tid)
    assert (t["amount"], t["open_rate"], t["stake_amount"], t["n_entries"]) == (2, 90.0, 180.0, 2)
    submit(led, "c", "sell", 1, 95.0)
    led.order_filled(order_id="c", qty=1, price=95.0, fee_cost=0, ts_ms=4)
    t = led.trade(tid)
    assert t["is_open"] and t["amount"] == 1 and t["stake_amount"] == 90.0
    submit(led, "d", "sell", 1, 100.0)
    led.order_filled(order_id="d", qty=1, price=100.0, fee_cost=0, ts_ms=5)
    t = led.trade(tid)
    assert not t["is_open"] and t["amount"] == 2 and t["close_profit_abs"] == pytest.approx(195 - 180)
    assert t["close_rate"] == pytest.approx(97.5)


def test_partial_fills_of_one_order():
    led = TradeLedger()
    tid = submit(led, "a", "buy", 3, 10.0)
    led.order_filled(order_id="a", qty=1, price=10.0, fee_cost=0, ts_ms=2)
    assert led.open_orders(tid) and led.trade(tid)["amount"] == 1
    led.order_filled(order_id="a", qty=2, price=10.3, fee_cost=0, ts_ms=3)
    t = led.trade(tid)
    assert not led.open_orders(tid) and t["amount"] == 3 and t["open_rate"] == pytest.approx(30.6 / 3)


def test_unfilled_entry_leaves_no_trade_and_ids_are_stable():
    led = TradeLedger()
    tid = submit(led, "a", "buy", 1, 10.0)
    led.order_canceled("a")
    assert led.trade(tid) is None and led.trades() == []
    assert led.order_filled(order_id="unknown", qty=1, price=1, fee_cost=0, ts_ms=1) is None
    assert submit(led, "b", "buy", 1, 10.0) > tid          # ids are never reused


def test_survives_reopen(tmp_path):
    path = str(tmp_path / "ledger.sqlite")
    led = TradeLedger(path)
    tid = submit(led, "a", "buy", 1, 10.0)
    led.order_filled(order_id="a", qty=1, price=10.0, fee_cost=0, ts_ms=2)
    led.set("blacklist", '["X/.*"]')
    again = TradeLedger(path)
    assert again.trade(tid)["amount"] == 1 and again.get("blacklist") == '["X/.*"]'


# ------------------------------------------------------------------ import_trade
X = dict(instrument="X-PERP.SIM", pair="X/USDT:USDT", strategy="s")
COLUMNS = ("is_open", "is_short", "amount", "open_rate", "stake_amount", "max_stake_amount", "entry_cost", "exit_cost",
           "fee_open_cost", "fee_close_cost", "close_rate", "close_profit_abs", "close_profit", "n_entries", "n_exits",
           "open_ts", "open_fill_ts", "close_ts", "min_rate", "max_rate", "funding_fees", "leverage")


def test_import_books_a_trade_as_its_orders_would():
    by_orders = TradeLedger()
    a = submit(by_orders, "a", "buy", 2, 100.0, ts=1, leverage=2.0, fee_rate=0.001)
    by_orders.order_filled(order_id="a", qty=2, price=100.0, fee_cost=0.2, ts_ms=1)
    submit(by_orders, "b", "buy", 1, 80.0, ts=2)
    by_orders.order_filled(order_id="b", qty=1, price=80.0, fee_cost=0.08, ts_ms=2)
    submit(by_orders, "c", "sell", 3, 95.0, ts=3)
    by_orders.order_filled(order_id="c", qty=3, price=95.0, fee_cost=0.285, ts_ms=3)

    imported = TradeLedger()
    b = imported.import_trade("book-1", **X, entries=[(1, 100.0, 2), (2, 80.0, 1)], exits=[(3, 95.0, 3)],
                              leverage=2.0, fee_rate=0.001, enter_tag="t", exit_reason="t")
    want, got = by_orders.trade(a), imported.trade(b)
    assert {k: got[k] for k in COLUMNS} == pytest.approx({k: want[k] for k in COLUMNS})
    assert [(o["side"], o["is_entry"], o["filled"], o["status"]) for o in imported.orders(b)] == [
        ("buy", 1, 2, "closed"), ("buy", 1, 1, "closed"), ("sell", 0, 3, "closed")]


def test_import_again_keeps_the_id_and_replaces_the_trade():
    led = TradeLedger()
    tid = led.import_trade("k", **X, entries=[(1, 10.0, 1)])
    assert led.trade(tid)["is_open"] and led.trade(tid)["amount"] == 1
    assert led.import_trade("k", **X, entries=[(1, 10.0, 1), (2, 8.0, 1)]) == tid          # a rung added
    assert led.trade(tid)["amount"] == 2 and len(led.orders(tid)) == 2
    assert led.import_trade("k", **X, entries=[(1, 10.0, 1), (2, 8.0, 1)], exits=[(3, 12.0, 2)]) == tid
    t = led.trade(tid)
    assert not t["is_open"] and t["close_profit_abs"] == pytest.approx(24 - 18) and len(led.orders(tid)) == 3
    assert led.import_trade("k2", **X, entries=[(4, 11.0, 1)]) > tid                      # the pair is free again
    assert [t["id"] for t in led.trades()] == [tid, tid + 1]


def test_import_reports_the_books_own_figures():
    led = TradeLedger()
    tid = led.import_trade("k", **X, entries=[(1, 100.0, 1), (2, 80.0, 1)], exits=[(3, 100.0, 2)],
                           open_rate=91.0, close_profit_abs=19.5, close_profit=0.11)
    t = led.trade(tid)
    assert (t["open_rate"], t["close_profit_abs"], t["close_profit"]) == (91.0, 19.5, 0.11)
    still_open = led.import_trade("o", **X, entries=[(4, 100.0, 1)], close_profit_abs=5.0)
    assert led.trade(still_open)["close_profit_abs"] is None                   # an open trade has no closed profit


def test_import_short_with_funding():
    by_orders = TradeLedger()
    a = submit(by_orders, "a", "sell", 1, 100.0, is_short=True)
    by_orders.order_filled(order_id="a", qty=1, price=100.0, fee_cost=0.05, ts_ms=2)
    by_orders.funding("X-PERP.SIM", 0.3)
    submit(by_orders, "b", "buy", 1, 90.0)
    by_orders.order_filled(order_id="b", qty=1, price=90.0, fee_cost=0.045, ts_ms=3)
    imported = TradeLedger()
    b = imported.import_trade("s", **X, is_short=True, funding_fees=0.3,
                              entries=[(2, 100.0, 1, 0.05)], exits=[(3, 90.0, 1, 0.045)])
    assert imported.trade(b)["close_profit_abs"] == pytest.approx(by_orders.trade(a)["close_profit_abs"])
    assert [o["side"] for o in imported.orders(b)] == ["sell", "buy"]


def test_import_closes_exactly_whatever_the_rounding():
    led = TradeLedger()
    tid = led.import_trade("r", **X, entries=[(1, 3.0, 0.1), (2, 3.0, 0.2)], exits=[(3, 3.1, 0.3)])
    assert not led.trade(tid)["is_open"]
    big = led.import_trade("b", **X, entries=[(4, 1.0, 12345.678), (5, 1.0, 0.0011)], exits=[(6, 1.1, 12345.6791)])
    assert not led.trade(big)["is_open"] and led.trade(big)["amount"] == pytest.approx(12345.6791)
    part = led.import_trade("p", **X, entries=[(7, 1.0, 10)], exits=[(8, 1.2, 4)])
    assert led.trade(part)["is_open"] and led.trade(part)["amount"] == pytest.approx(6)


def test_import_refuses_what_the_ledger_cannot_hold():
    led = TradeLedger()
    tid = led.import_trade("one", **X, entries=[(1, 10.0, 1)])
    with pytest.raises(ValueError, match="open trade already"):
        led.import_trade("two", **X, entries=[(2, 10.0, 1)])
    with pytest.raises(ValueError, match="sell more"):
        led.import_trade("one", **X, entries=[(1, 10.0, 1)], exits=[(2, 11.0, 2)])
    with pytest.raises(ValueError, match="before its last exit"):
        led.import_trade("one", **X, entries=[(1, 10.0, 1)], exits=[(2, 11.0, 1), (3, 11.0, 1)])
    with pytest.raises(ValueError, match="no entry"):
        led.import_trade("three", **X, entries=[])
    with pytest.raises(ValueError, match="positive"):
        led.import_trade("three", **X, entries=[(1, 0.0, 1)])
    assert [t["id"] for t in led.trades()] == [tid] and led.trade(tid)["amount"] == 1      # nothing half-booked


def test_import_into_a_ledger_from_before_import_existed(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite"
    db = sqlite3.connect(path)
    db.executescript(SCHEMA_BEFORE_IMPORT)
    db.execute("INSERT INTO trades(instrument,pair,strategy,is_open) VALUES('Y-PERP.SIM','Y/USDT:USDT','s',0)")
    db.commit()
    db.close()
    led = TradeLedger(str(path))
    assert led.trade(1)["pair"] == "Y/USDT:USDT" and led.trade(1)["ext_id"] is None
    assert led.import_trade("k", **X, entries=[(1, 10.0, 1)]) == 2
    assert TradeLedger(str(path)).import_trade("k", **X, entries=[(1, 10.0, 2)]) == 2


SCHEMA_BEFORE_IMPORT = """
CREATE TABLE trades (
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
  amount_precision REAL, price_precision REAL
);
"""
