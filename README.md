# ftbridge

A freqtrade-compatible REST API for trading bots that run on another engine, so that
[FreqUI](https://github.com/freqtrade/frequi) — and anything else that speaks the freqtrade API —
can show and control them. The first supported engine is
[NautilusTrader](https://github.com/nautechsystems/nautilus_trader) 2.0.

You keep your strategy on the engine you chose; the dashboard sees a freqtrade bot: charts with
your indicators and signals, open and closed trades, balance, profit statistics, logs, start /
pause / stop, manual entry, full and partial forced exit, trade deletion, blacklist and pair locks.

> This is an independent community project. It is not affiliated with, endorsed by, or supported
> by Nautech Systems Pty Ltd or the official NautilusTrader project, nor by the freqtrade project.

**Status: early.** Paper trading (NautilusTrader sandbox execution) is what has been exercised.
Nothing here has been run with real money; see [Limitations](#limitations).

## Quick start

```bash
pip install -e ".[nautilus]"
python -m ftbridge.install_ui --dir ui        # downloads a FreqUI release (GPL-3.0, not shipped here)
FTB_PASSWORD=change-me python examples/ema_cross_paper.py
```

NautilusTrader 2.0 needs Python 3.13 or newer. Open <http://127.0.0.1:8080>, log in as `bot` with that
password. The example trades three Binance
USD-M perpetuals on paper with a plain EMA cross; it shows the wiring and is not a trading idea.

## Using it in a strategy

```python
from ftbridge import Bridge, BridgeConfig, TradeLedger
from ftbridge.nautilus import StrategyLink
from ftbridge.runner import run_with_api

class MyStrategy(Strategy):
    def __init__(self, bridge):
        super().__init__()
        self.link = StrategyLink(self, bridge)

    # forward two callbacks
    def on_order_event(self, event):   self.link.on_order_event(event)
    def on_funding_rate(self, update): self.link.on_funding_rate(update)

    def on_start(self):
        self.link.start(self.instrument_ids)          # pair names, quotes, the 1 s service timer
        ...

    def on_bar(self, bar):
        ...
        self.link.record_candle(bar, {"my_indicator": value}, enter_long=signal)   # for the chart
        if signal and self.link.can_enter(instrument_id):                # running, not blacklisted / locked
            self.link.enter(instrument_id, quantity, tag="my_signal")
        elif exit_signal:
            self.link.exit(instrument_id, tag="my_exit")

bridge = Bridge(TradeLedger("bot.sqlite"), BridgeConfig(bot_name="my-bot", strategy="MyStrategy", timeframe="1h"))
node = ...build a LiveNode, add MyStrategy(bridge)...
run_with_api(node, bridge, username="bot", password="...", port=8080, ui_dir="ui")
```

`link.enter()` / `link.exit()` place market orders and book them; `link.track(order, tag=...)`
books an order you build and submit yourself. Manual orders from the UI are carried out by the
link's timer; set `link.on_force_enter` / `link.on_force_exit` to size or route them your own way.

## Without an engine link: import a book, serve it read-only

A bot that already keeps its own book (a JSON file, its own database) can be shown without `StrategyLink`: import its
trades into the ledger and serve the API with `read_only=True`.

```python
from ftbridge.api import create_app

bridge = Bridge(TradeLedger(), BridgeConfig(bot_name="my-bot", strategy="MyStrategy", timeframe="15m"))
bridge.register_instrument("BTCUSDT-PERP.BINANCE", "BTC/USDT:USDT")
for key, t in my_book_oldest_first():                       # again whenever the book changes
    bridge.import_trade(key, instrument_id="BTCUSDT-PERP.BINANCE",
                        entries=[(t.open_ms, t.open_price, t.amount)],
                        exits=[(t.close_ms, t.close_price, t.amount)] if t.closed else [],
                        enter_tag=t.tag, exit_reason=t.reason, close_profit_abs=t.pnl)
app = create_app(bridge, username="bot", password="...", read_only=True)
```

- `import_trade(ext_id, ...)` books a whole trade from its fills (`(ts_ms, price, amount[, fee_cost])`, oldest first)
  and books it again each time it is called with the same `ext_id`, keeping its trade id. The book's own figures win
  where it gives them: `open_rate` (e.g. its average entry), `close_profit_abs` and `close_profit` of a closed trade.
  An instrument has one open trade at a time, so import oldest first.
- `read_only=True`: every route that would change the bot (start / pause / stop, reload, forced entries and exits,
  trade deletion, blacklist, locks) answers 403 after the login check; reads, sign-in and `POST pair_candles` work, and
  `show_config` offers no manual entry.

## How it works

| Part | Role |
|---|---|
| `ftbridge.ledger` | SQLite ledger in freqtrade terms: a *trade* is one open-to-flat cycle of a position with its orders, fees and funding. Trade ids are stable across restarts. No engine imports. |
| `ftbridge.bridge` | Shared state: the ledger, pair names, last prices, analysed candles, logs, bot state, blacklist, locks, and the queue of commands from the UI. No engine imports. |
| `ftbridge.api` | FastAPI application with freqtrade's `api/v1` routes, auth (basic + JWT) and error format; can serve the FreqUI bundle. |
| `ftbridge.nautilus` | `StrategyLink`: feeds the bridge from a NautilusTrader strategy and executes UI commands on the engine thread. The only module that imports `nautilus_trader`. |
| `ftbridge.runner` | Runs the API in its own thread beside the node. |

The API threads never touch engine objects — they read the ledger and the bridge only — and the
engine thread never waits for the API.

**Restarts.** The ledger is on disk. Indicators are yours to rebuild (request history on start).
For the engine's own orders and positions give NautilusTrader a cache database (see `FTB_REDIS` in
the example): a paper position then comes back with its true entry price. NautilusTrader refuses a
database-backed cache under `run_async()`, which is why `run_with_api` starts the node with `run()`.
Without a cache database the link re-opens, unbooked, the paper positions the ledger says are open.

## API coverage

Checked against freqtrade 2026.10 (`api_version` 2.51): **53 of its 83 routes**.

- Implemented: all 41 routes of trading mode, the 9 core ones, login / token refresh, the message
  websocket (accepts the connection; pushes nothing yet, FreqUI falls back to polling).
- Not implemented: the 30 routes of freqtrade's *webserver mode* — backtesting, background jobs,
  data download, pair history, pairlist evaluation, lookahead / recursive analysis, and the lists of
  strategies, exchanges, hyperopt losses and FreqAI models. FreqUI offers those pages only for a bot
  in webserver mode.
- No-ops by nature here: `reload_config`, trade custom data (always empty).

## Verifying

```bash
pip install -e ".[test]" && pytest                      # ledger arithmetic + response shapes, synthetic data
```

`tests/fixtures/shapes/` holds type-only descriptions of freqtrade's responses (field names and
types, no values); the tests build an invented bot and compare. Two tools check a *running* bot:

- `tools/validate_against_freqtrade.py` — run inside a freqtrade image, validates every GET response
  against freqtrade's own pydantic models.
- `tools/ui_smoke.py` — drives the real FreqUI in headless Chromium and reports every API call it
  makes, with status codes and console errors.

## Limitations

- **Paper only so far.** With a real venue the exchange is the source of truth and NautilusTrader
  reconciles against it on start; rebuilding the ledger from that is not written.
- Orders placed by the link are market orders. Limit orders work through `link.track()`, but
  repricing and timeouts are the strategy's business.
- Funding in paper mode is accrued from the venue's funding-rate stream at the funding timestamp
  (`amount × price × rate`); this path has seen little use.
- Statistics follow freqtrade's formulas but are computed from the ledger, in the stake currency;
  fiat conversion is 1:1.
- One strategy per bridge, as in freqtrade: one bot, one API port. Run several nodes for several
  strategies; FreqUI handles many bots.
- A quote stream per instrument costs CPU; a bot of 15 instruments used about 6 % of one core.
- `nautilus_trader` 2.0 is in release candidates; its Python API still moves. Its WebSocket client
  takes `http(s)` proxies only, not SOCKS.

## Security

The API can start, stop and place orders for the bot. It listens on `127.0.0.1` unless told otherwise;
if you expose it, put it behind TLS and keep the password and the JWT secret out of the repository.
There is no rate limiting and no audit log.

## Licence and acknowledgements

GPL-3.0-or-later. The API shapes, the error format and the statistics follow
[freqtrade](https://github.com/freqtrade/freqtrade) (GPL-3.0), whose REST API this project
re-implements for other engines. FreqUI is a separate GPL-3.0 project and is downloaded, not
bundled. NautilusTrader is LGPL-3.0 and is used as a library.
