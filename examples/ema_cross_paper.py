"""
Example: a NautilusTrader paper bot that FreqUI can open.

A deliberately plain strategy - long when the fast EMA of 1-minute closes is above the slow one -
on Binance USD-M perpetuals, with fills simulated by the NautilusTrader sandbox (no API keys, no real
orders).  It is here to show the wiring, not to make money.

    python -m ftbridge.install_ui --dir ui          # once: download FreqUI
    FTB_PASSWORD=change-me python examples/ema_cross_paper.py
    # then open http://127.0.0.1:8080 and log in as "bot"

Environment: FTB_USERNAME (bot), FTB_PASSWORD (required), FTB_HOST (127.0.0.1), FTB_PORT (8080),
FTB_DB (ema_cross.sqlite), FTB_UI (ui), FTB_PROXY_URL (http://... for REST and WebSockets, optional),
FTB_REDIS (host:port; keeps NautilusTrader's orders and positions across restarts, optional).
"""
from __future__ import annotations

import os
from decimal import Decimal

from nautilus_trader.adapters.binance import BinanceDataClientConfig
from nautilus_trader.adapters.binance import BinanceDataClientFactory
from nautilus_trader.adapters.binance import BinanceEnvironment
from nautilus_trader.adapters.binance import BinanceInstrumentProviderConfig
from nautilus_trader.adapters.binance import BinanceProductType
from nautilus_trader.adapters.sandbox import SandboxExecutionClientConfig
from nautilus_trader.adapters.sandbox import SandboxExecutionClientFactory
from nautilus_trader.common import Environment
from nautilus_trader.config import LiveRiskEngineConfig
from nautilus_trader.execution import MakerTakerFeeModel
from nautilus_trader.infrastructure import RedisCacheConfig
from nautilus_trader.live import LiveNode
from nautilus_trader.model import AccountId, AccountType, BarType, Currency, InstrumentId, Money, OmsType
from nautilus_trader.model import TraderId, Venue
from nautilus_trader.trading import Strategy

from ftbridge import Bridge, BridgeConfig, TradeLedger
from ftbridge.nautilus import StrategyLink
from ftbridge.runner import run_with_api

SYMBOLS = ["BTCUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE", "SOLUSDT-PERP.BINANCE"]
FAST, SLOW = 5, 20
STAKE = 100.0            # quote currency per trade
FEE = "0.0005"


class EmaCross(Strategy):
    def __new__(cls, *_args, **_kwargs):
        return super().__new__(cls)          # the pyo3 base accepts only `config`

    def __init__(self, bridge: Bridge) -> None:
        super().__init__()
        self.link = StrategyLink(self, bridge)
        self.ids = [InstrumentId.from_str(s) for s in SYMBOLS]
        self.bar_types = {i: BarType.from_str(f"{i}-1-MINUTE-LAST-EXTERNAL") for i in self.ids}
        self.ema: dict = {i: [None, None] for i in self.ids}
        self.seen: dict = {}
        self.ready: set = set()

    # ---- the two callbacks the link needs
    def on_order_event(self, event) -> None:
        self.link.on_order_event(event)

    def on_funding_rate(self, update) -> None:
        self.link.on_funding_rate(update)

    # ---- strategy
    def on_start(self) -> None:
        self.link.start(self.ids)
        for iid in self.ids:
            self.request_bars(self.bar_types[iid], limit=200)      # history for the EMAs and the chart

    def on_historical_bars(self, bars) -> None:
        if not bars:
            return
        iid = bars[0].bar_type.instrument_id
        for bar in bars:
            self.analyse(bar)
        if iid not in self.ready:                                  # live bars only once the history is in
            self.ready.add(iid)
            self.subscribe_bars(self.bar_types[iid])

    def on_bar(self, bar) -> None:
        signal = self.analyse(bar)
        iid = bar.bar_type.instrument_id
        if signal is None or iid not in self.ready or self.link.stopped:
            return
        has_position = bool(self.cache.positions_open(instrument_id=iid))
        if signal and not has_position and self.link.can_enter(iid):
            qty = self.link.stake_quantity(iid, min(STAKE, self.link.bridge.wallet()["available"]))
            if qty is not None:
                self.link.enter(iid, qty, tag="ema_cross_up")
        elif not signal and has_position:
            self.link.exit(iid, tag="ema_cross_down")

    def analyse(self, bar):
        """Update the EMAs with a closed bar and record it for the chart. Returns the long/flat signal."""
        iid = bar.bar_type.instrument_id
        if bar.ts_event <= self.seen.get(iid, 0):
            return None                                             # history and the stream may overlap
        self.seen[iid] = bar.ts_event
        close = float(bar.close)
        fast, slow = self.ema[iid]
        fast = close if fast is None else fast + 2.0 / (FAST + 1) * (close - fast)
        slow = close if slow is None else slow + 2.0 / (SLOW + 1) * (close - slow)
        was_above = None if self.ema[iid][0] is None else self.ema[iid][0] > self.ema[iid][1]
        self.ema[iid] = [fast, slow]
        above = fast > slow
        self.link.record_candle(bar, {"ema_fast": fast, "ema_slow": slow},
                                enter_long=above and was_above is False, exit_long=(not above) and bool(was_above),
                                enter_tag="ema_cross_up" if above and was_above is False else "",
                                exit_tag="ema_cross_down" if (not above) and was_above else "")
        return above


def main() -> None:
    env = os.environ.get
    password = env("FTB_PASSWORD")
    if not password:
        raise SystemExit("set FTB_PASSWORD (the password FreqUI will ask for)")
    bridge = Bridge(TradeLedger(env("FTB_DB", "ema_cross.sqlite")), BridgeConfig(
        bot_name="ema-cross-paper", strategy="EmaCross", strategy_version="example", timeframe="1m",
        stake_amount=STAKE, max_open_trades=len(SYMBOLS), dry_run_wallet=1000.0, fee=float(FEE),
        force_entry_enable=True, strategy_file=__file__,
        plot_config={"main_plot": {"ema_fast": {"color": "#ff9800"}, "ema_slow": {"color": "#2196f3"}}, "subplots": {}}))

    builder = (
        LiveNode.builder("EMA-CROSS-PAPER", TraderId.from_str("EMACROSS-001"), Environment.SANDBOX)
        .with_reconciliation(reconciliation=False)
        .with_risk_engine_config(LiveRiskEngineConfig(bypass=True))
    )
    if env("FTB_REDIS"):
        host, _, port = env("FTB_REDIS").partition(":")
        builder = builder.with_cache_database_factory(RedisCacheConfig(host=host, port=int(port or 6379)))
    usdt = Currency.from_str("USDT")
    node = (
        builder
        .add_data_client(None, BinanceDataClientFactory(), BinanceDataClientConfig(
            product_type=BinanceProductType.USD_M, environment=BinanceEnvironment.LIVE,
            proxy_url=env("FTB_PROXY_URL") or None,
            instrument_provider=BinanceInstrumentProviderConfig(load_all=False, load_ids=SYMBOLS)))
        .add_simulated_exec_client("BINANCE", SandboxExecutionClientFactory(), SandboxExecutionClientConfig(
            venue=Venue("BINANCE"), starting_balances=[Money(1_000_000.0, usdt)],
            account_id=AccountId.from_str("BINANCE-SANDBOX-001"), oms_type=OmsType.NETTING,
            account_type=AccountType.MARGIN, default_leverage=Decimal(1), bar_execution=False,
            fee_model=MakerTakerFeeModel(maker_rate=Decimal(FEE), taker_rate=Decimal(FEE))))
        .build()
    )
    node.add_strategy(EmaCross(bridge))
    ui = env("FTB_UI", "ui")
    run_with_api(node, bridge, username=env("FTB_USERNAME", "bot"), password=password,
                 host=env("FTB_HOST", "127.0.0.1"), port=int(env("FTB_PORT", "8080")),
                 ui_dir=ui if os.path.isdir(ui) else None)


if __name__ == "__main__":
    main()
