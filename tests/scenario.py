"""A synthetic bot: invented instruments, prices and trades. Nothing here comes from a real account."""
from __future__ import annotations

import time

from ftbridge import Bridge, BridgeConfig, TradeLedger

HOUR = 3_600_000
T0 = (int(time.time() * 1000) // HOUR - 200) * HOUR       # 200 hours ago, on the hour
PAIRS = {"AAAUSDT-PERP.SIM": "AAA/USDT:USDT", "BBBUSDT-PERP.SIM": "BBB/USDT:USDT", "CCCUSDT-PERP.SIM": "CCC/USDT:USDT"}
FEE = 0.0005


def fill(bridge: Bridge, instrument: str, side: str, qty: float, price: float, ts: int, tag: str, order_id: str) -> None:
    bridge.order_submitted(instrument_id=instrument, order_id=order_id, side=side, amount=qty, price=price, tag=tag, ts_ms=ts)
    bridge.order_filled(order_id=order_id, instrument_id=instrument, qty=qty, price=price, fee=qty * price * FEE, ts_ms=ts + 250)


def round_trip(bridge: Bridge, n: int, instrument: str, qty: float, px_in: float, px_out: float, hour_in: int,
               hours: int, tags=("signal_up", "signal_down"), funding: float = 0.0) -> None:
    fill(bridge, instrument, "buy", qty, px_in, T0 + hour_in * HOUR, tags[0], f"O-{n}-in")
    if funding:
        bridge.funding(instrument, funding)
    fill(bridge, instrument, "sell", qty, px_out, T0 + (hour_in + hours) * HOUR, tags[1], f"O-{n}-out")


def build() -> Bridge:
    bridge = Bridge(TradeLedger(), BridgeConfig(
        bot_name="synthetic", strategy="DemoStrategy", strategy_version="0.0", timeframe="1h", max_open_trades=3,
        dry_run_wallet=1000.0, force_entry_enable=True,
        plot_config={"main_plot": {"ema_fast": {"color": "#ff9800"}}, "subplots": {}}))
    for instrument, pair in PAIRS.items():
        bridge.register_instrument(instrument, pair, amount_step=0.01, price_step=0.001, price_decimals=3)
    a, b, c = PAIRS
    round_trip(bridge, 1, a, 10.0, 10.0, 11.0, 5, 12, funding=-0.02)                 # winner
    round_trip(bridge, 2, b, 5.0, 20.0, 19.0, 30, 6, tags=("signal_up", "stop"))      # loser
    round_trip(bridge, 3, a, 8.0, 11.5, 11.2, 60, 20)                                 # loser
    round_trip(bridge, 4, b, 6.0, 18.0, 18.9, 90, 30, funding=0.01)                   # winner
    fill(bridge, c, "buy", 2.0, 50.0, T0 + 150 * HOUR, "signal_up", "O-5-in")         # still open
    for i, instrument in enumerate(PAIRS):
        base = (10.0, 20.0, 50.0)[i]
        for h in range(170, 200):
            px = base * (1 + 0.002 * ((h * (i + 3)) % 11 - 5))
            bridge.record_candle(instrument, T0 + h * HOUR, px, px * 1.01, px * 0.99, px * 1.003, 1000.0 + h,
                                 {"ema_fast": px * 0.999, "ema_slow": px * 0.997},
                                 enter_long=h % 9 == 0, exit_long=h % 9 == 4,
                                 enter_tag="signal_up" if h % 9 == 0 else "", exit_tag="signal_down" if h % 9 == 4 else "")
    bridge.price(c, 51.0)
    bridge.log("synthetic", "INFO", "scenario built")
    return bridge
