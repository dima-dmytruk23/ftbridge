"""
NautilusTrader side of the bridge: `StrategyLink` connects one strategy to a `Bridge`.

A strategy owns a link and forwards two callbacks to it:

    def on_order_event(self, event):  self.link.on_order_event(event)
    def on_funding_rate(self, update): self.link.on_funding_rate(update)

Orders placed through `link.enter()` / `link.exit()` (or registered with `link.track()`) become
freqtrade-style trades in the ledger; a one-second timer carries out what the UI asks for (manual
entries and exits, trade deletion, order cancelling), marks prices, accrues funding in paper mode and
re-opens paper positions the engine no longer has after a restart.

This is the only module of the package that imports nautilus_trader (tested with 2.0.0rc9).
"""
from __future__ import annotations

import json
import time
from typing import Callable

from nautilus_trader.model import ClientOrderId, OrderSide, Quantity, TimeInForce

from .bridge import Bridge

_ENDED = {"OrderRejected", "OrderCanceled", "OrderExpired", "OrderDenied"}


def pair_name(instrument) -> str:
    """freqtrade-style pair of an instrument: 'BTC/USDT:USDT' for a perpetual or future, 'BTC/USDT' for spot."""
    try:
        base, quote = instrument.base_currency.code, instrument.quote_currency.code
    except AttributeError:
        return str(instrument.id.symbol)
    settle = getattr(instrument, "settlement_currency", None)
    if settle is not None and type(instrument).__name__ in ("CryptoPerpetual", "CryptoFuture", "PerpetualContract"):
        return f"{base}/{quote}:{settle.code}"
    return f"{base}/{quote}"


class StrategyLink:
    def __init__(self, strategy, bridge: Bridge, *, restore_positions: bool = True, accrue_funding: bool = True,
                 tick_ms: int = 1000) -> None:
        self.strategy = strategy
        self.bridge = bridge
        self.restore_positions = restore_positions      # paper mode: re-open ledger trades the engine lost
        self.accrue_funding = accrue_funding            # paper mode: book funding from the venue's rates
        self.on_force_enter: Callable | None = None     # (instrument_id, tag, stake, side) -> None
        self.on_force_exit: Callable | None = None      # (instrument_id, tag, quantity or None) -> None
        self._tick_ns = tick_ms * 1_000_000
        self._ids: dict = {}                            # str(instrument id) -> InstrumentId
        self._instruments: dict = {}
        self._funding: dict = {}                        # instrument id -> (rate, next funding ns)
        self._funding_done: dict = {}
        self._restore_try: dict = {}
        self._last_day: int | None = None

    # ---------------------------------------------------------------- start
    def start(self, instrument_ids, *, quotes: bool = True, funding_rates: bool = True) -> None:
        """Call from the strategy's on_start once the instruments are in the cache."""
        s, b = self.strategy, self.bridge
        for iid in instrument_ids:
            inst = s.cache.instrument(iid)
            if inst is None:
                b.log("ftbridge.link", "ERROR", f"instrument {iid} is not loaded")
                continue
            self._ids[str(iid)] = iid
            self._instruments[iid] = inst
            b.register_instrument(str(iid), pair_name(inst), amount_step=10.0 ** -inst.size_precision,
                                  price_step=10.0 ** -inst.price_precision, price_decimals=inst.price_precision)
            if quotes:
                s.subscribe_quotes(iid)                 # fills of paper orders and the UI's current rate
            if funding_rates and type(inst).__name__ in ("CryptoPerpetual", "PerpetualContract"):
                s.subscribe_funding_rates(iid)
        s.clock.set_timer_ns(f"ftbridge-tick-{id(self)}", self._tick_ns, callback=self._tick)
        b.log("ftbridge.link", "INFO", f"linked {len(self._ids)} instrument(s)")

    def pair(self, instrument_id) -> str:
        return self.bridge.pair(str(instrument_id))

    def instrument_id(self, pair: str):
        return self._ids.get(self.bridge.instrument(pair) or "")

    # --------------------------------------------------------------- orders
    def quantity(self, instrument_id, amount: float) -> Quantity:
        """`amount` rounded DOWN to the instrument's size step."""
        prec = self._instruments[instrument_id].size_precision
        step = 10 ** prec
        return Quantity.from_str(f"{int(float(amount) * step + 1e-9) / step:.{prec}f}")

    def stake_quantity(self, instrument_id, stake: float, price: float | None = None) -> Quantity | None:
        """Quantity that `stake` (in quote currency) buys at `price` (default: the current ask)."""
        if price is None:
            quote = self.strategy.cache.quote(instrument_id)
            price = float(quote.ask_price) if quote is not None else None
        if not price or stake <= 0:
            return None
        qty = self.quantity(instrument_id, stake / price)
        return qty if float(qty) > 0 else None

    def default_stake(self) -> float:
        """A configured numeric stake, or freqtrade's 'unlimited' rule: wallet * ratio / max_open_trades."""
        cfg = self.bridge.config
        w = self.bridge.wallet()
        try:
            return min(float(cfg["stake_amount"]), w["available"])
        except (TypeError, ValueError):
            slots = max(1, int(cfg.get("max_open_trades") or 1))
            return min(w["total"] * w["ratio"] / slots, w["available"])

    def track(self, order, *, tag: str = "", price: float | None = None, short: bool = False,
              leverage: float = 1.0, order_type: str = "market") -> int:
        """Register an order the strategy is about to submit itself. Returns the trade id."""
        side = str(getattr(order, "side", getattr(order, "order_side", ""))).upper()
        return self.bridge.order_submitted(
            instrument_id=str(order.instrument_id), order_id=str(order.client_order_id),
            side="buy" if "BUY" in side else "sell", amount=float(order.quantity), price=price, tag=tag,
            ts_ms=self.strategy.clock.timestamp_ns() // 1_000_000, order_type=order_type, is_short=short,
            leverage=leverage)

    def enter(self, instrument_id, quantity, *, tag: str = "", short: bool = False, leverage: float = 1.0):
        """Market entry. `quantity` is a Quantity or a number in base units. Returns the order, or None."""
        s = self.strategy
        qty = quantity if isinstance(quantity, Quantity) else self.quantity(instrument_id, quantity)
        if float(qty) <= 0:
            return None
        quote = s.cache.quote(instrument_id)
        price = None if quote is None else float(quote.bid_price if short else quote.ask_price)
        order = s.order_factory.market(instrument_id=instrument_id, order_side=OrderSide.SELL if short else OrderSide.BUY,
                                       quantity=qty, time_in_force=TimeInForce.GTC)
        self.track(order, tag=tag, price=price, short=short, leverage=leverage)
        s.submit_order(order)
        return order

    def exit(self, instrument_id, *, tag: str = "", quantity=None):
        """Market exit of the open position, fully or by `quantity`. Returns the order, or None."""
        s = self.strategy
        positions = s.cache.positions_open(instrument_id=instrument_id)
        if not positions:
            return None
        pos = positions[0]
        qty = pos.quantity
        if quantity is not None:
            part = quantity if isinstance(quantity, Quantity) else self.quantity(instrument_id, quantity)
            if 0 < float(part) < float(pos.quantity):
                qty = part
        quote = s.cache.quote(instrument_id)
        price = None if quote is None else float(quote.bid_price if pos.is_long else quote.ask_price)
        order = s.order_factory.market(instrument_id=instrument_id,
                                       order_side=OrderSide.SELL if pos.is_long else OrderSide.BUY,
                                       quantity=qty, time_in_force=TimeInForce.GTC, reduce_only=True)
        self.track(order, tag=tag, price=price)
        s.submit_order(order)
        return order

    # ---------------------------------------------------- callbacks to forward
    def on_order_event(self, event) -> None:
        name = type(event).__name__
        if name == "OrderFilled":
            fee = float(event.commission.as_double()) if event.commission is not None else 0.0
            self.bridge.order_filled(order_id=str(event.client_order_id), instrument_id=str(event.instrument_id),
                                     qty=float(event.last_qty), price=float(event.last_px), fee=fee,
                                     ts_ms=event.ts_event // 1_000_000)
        elif name in _ENDED:
            reason = getattr(event, "reason", "") or ""
            self.bridge.order_canceled(str(event.client_order_id))
            self.bridge.log("ftbridge.link", "WARNING", f"{name} {event.client_order_id} {reason}".strip())

    def on_funding_rate(self, update) -> None:
        self._funding[update.instrument_id] = (float(update.rate), update.next_funding_ns)

    # --------------------------------------------------------------- helpers
    @property
    def stopped(self) -> bool:
        """True while the UI has the bot stopped: a strategy should then leave its positions alone."""
        return self.bridge.state == "stopped"

    def open_trade(self, instrument_id):
        return self.bridge.ledger.open_trade_for(str(instrument_id))

    def can_enter(self, instrument_id, side: str = "long") -> bool:
        """Signal entries: bot running, pair neither blacklisted nor locked, no trade open or being opened."""
        pair = self.pair(instrument_id)
        return (self.bridge.entry_blocked(pair, side) is None and self.open_trade(instrument_id) is None
                and pair not in self.bridge.pending_entries)

    def record_candle(self, bar, indicators: dict | None = None, *, interval_ns: int | None = None, **signals) -> None:
        """Store an analysed candle for the chart. Signals: enter_long, exit_long, enter_short, exit_short
        (bool) and enter_tag, exit_tag (str). Bars may be stamped at the close or 1 ms before it."""
        step = interval_ns or int(self.bridge.config["timeframe_min"]) * 60_000_000_000
        open_ns = -(-bar.ts_event // step) * step - step
        self.bridge.record_candle(str(bar.bar_type.instrument_id), open_ns // 1_000_000, float(bar.open),
                                  float(bar.high), float(bar.low), float(bar.close), float(bar.volume),
                                  indicators, **signals)

    # ------------------------------------------------------------------ tick
    def _restore(self) -> list:
        """Re-open, unbooked, the positions of ledger trades the engine does not have (paper mode after a
        restart without a cache database). Needs a live quote, so it is retried. Returns what is still missing."""
        s, missing, now = self.strategy, [], time.time()
        for t in self.bridge.ledger.trades(is_open=True):
            iid = self._ids.get(t["instrument"])
            if iid is None or t["amount"] <= 0 or s.cache.positions_open(instrument_id=iid):
                continue
            if s.cache.orders_open(instrument_id=iid) or self.bridge.ledger.open_orders(t["id"]):
                continue                                     # an entry is still working
            missing.append(iid)
            if s.cache.quote(iid) is None or now - self._restore_try.get(iid, 0.0) < 3.0:
                continue
            self._restore_try[iid] = now
            s.submit_order(s.order_factory.market(
                instrument_id=iid, order_side=OrderSide.SELL if t["is_short"] else OrderSide.BUY,
                quantity=self.quantity(iid, t["amount"]), time_in_force=TimeInForce.GTC))
            self.bridge.log("ftbridge.link", "INFO", f"restoring paper position {t['pair']} {t['amount']}")
        return missing

    def unrestored(self) -> list:
        """Instruments whose ledger trade has no engine position yet; a strategy should skip them."""
        return self._restore() if self.restore_positions else []

    def _tick(self, _event) -> None:
        s, b = self.strategy, self.bridge
        now = time.time()
        b.last_process_ts = now
        for key, iid in self._ids.items():
            quote = s.cache.quote(iid)
            if quote is not None:
                b.price(key, (float(quote.bid_price) + float(quote.ask_price)) / 2.0)
        if self.restore_positions:
            self._restore()
        now_ns = s.clock.timestamp_ns()
        if self.accrue_funding:
            for iid, (rate, nxt) in list(self._funding.items()):
                if nxt and now_ns >= nxt and self._funding_done.get(iid) != nxt:
                    self._funding_done[iid] = nxt
                    t = b.ledger.open_trade_for(str(iid))
                    px = b.last_price(self.pair(iid))
                    if t is not None and px:
                        paid = t["amount"] * px * rate * (1 if t["is_short"] else -1)
                        b.funding(str(iid), paid)
                        b.log("ftbridge.link", "INFO", f"funding {t['pair']} {paid:+.6f} (rate {rate:+.6f})")
        while not b.commands.empty():
            self._command(*b.commands.get_nowait())
        day = int(now // 86400)
        if day != self._last_day:
            if self._last_day is not None:
                hist = json.loads(b.ledger.get("wallet_history", "{}") or "{}")
                total = b.wallet()["total"]
                for t in b.ledger.trades(is_open=True):
                    total += b.ledger.open_profit(t, b.last_price(t["pair"]) or t["open_rate"])[0]
                hist[str(day * 86_400_000)] = total
                b.ledger.set("wallet_history", json.dumps(hist))
            self._last_day = day

    def _command(self, cmd: str, target, *rest) -> None:
        s, b = self.strategy, self.bridge
        if cmd == "force_enter":                             # target is the pair
            tag, stake, side = (list(rest) + [None, None, None])[:3]
            iid = self.instrument_id(target)
            b.pending_entries.discard(target)
            # the ledger knows an order the moment it is submitted; the engine position appears later
            if iid is None or self.open_trade(iid) is not None or s.cache.positions_open(instrument_id=iid):
                return
            if s.cache.quote(iid) is None:
                b.log("ftbridge.link", "ERROR", f"manual entry {target}: no quote yet")
            elif self.on_force_enter is not None:
                self.on_force_enter(iid, tag or "force_entry", stake, side or "long")
            else:
                qty = self.stake_quantity(iid, stake if stake else self.default_stake())
                if qty is not None:
                    self.enter(iid, qty, tag=tag or "force_entry", short=(side == "short"))
            return
        t = b.ledger.trade(target)
        if t is None:
            return
        iid = self._ids.get(t["instrument"])
        positions = s.cache.positions_open(instrument_id=iid) if iid is not None else []
        if cmd == "force_exit" and t["is_open"]:
            amount = rest[0] if rest else None
            if not positions:
                b.log("ftbridge.link", "ERROR", f"force exit {target}: the engine has no position")
            elif self.on_force_exit is not None:
                self.on_force_exit(iid, "force_exit", amount)
            else:
                partial = amount is not None and amount < float(positions[0].quantity) - 1e-12
                self.exit(iid, tag="partial_exit" if partial else "force_exit", quantity=amount if partial else None)
        elif cmd == "delete_trade":
            for o in b.ledger.open_orders(target):
                s.cancel_order(ClientOrderId(o["order_id"]))
            b.ledger.delete_trade(target)                    # first: the flattening fill must not be booked
            if positions:
                pos = positions[0]
                s.submit_order(s.order_factory.market(
                    instrument_id=iid, order_side=OrderSide.SELL if pos.is_long else OrderSide.BUY,
                    quantity=pos.quantity, time_in_force=TimeInForce.GTC, reduce_only=True))
            b.log("ftbridge.link", "INFO", f"deleted open trade {target} ({t['pair']}), position flattened")
        elif cmd == "cancel_open_order":
            for o in b.ledger.open_orders(target):
                s.cancel_order(ClientOrderId(o["order_id"]))
                b.log("ftbridge.link", "INFO", f"cancel requested for order {o['order_id']}")
