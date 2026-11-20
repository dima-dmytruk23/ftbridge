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
