import base64

import pytest
from fastapi.testclient import TestClient

from ftbridge.api import create_app
from scenario import FEE, PAIRS, build
from shapecheck import diff, load

USER, PWD = "tester", "secret"
BASIC = {"Authorization": "Basic " + base64.b64encode(f"{USER}:{PWD}".encode()).decode()}

ENDPOINTS = {
    "ping": "ping", "version": "version", "show_config": "show_config", "status": "status",
    "trades": "trades?limit=500", "trade": "trade/1", "profit": "profit", "balance": "balance", "count": "count",
    "daily": "daily?timescale=7", "weekly": "weekly?timescale=4", "monthly": "monthly?timescale=3",
    "performance": "performance", "entries": "entries", "exits": "exits", "mix_tags": "mix_tags", "stats": "stats",
    "whitelist": "whitelist", "blacklist": "blacklist", "locks": "locks", "logs": "logs?limit=30",
    "sysinfo": "sysinfo", "health": "health", "historic_balance": "historic_balance", "markets": "markets",
    "strategy": "strategy/DemoStrategy", "trades_open_custom-data": "trades/open/custom-data",
    "pair_candles": "pair_candles?pair=AAA%2FUSDT%3AUSDT&timeframe=1h&limit=5",
}


@pytest.fixture()
def bot():
    return build()


@pytest.fixture()
def client(bot):
    return TestClient(create_app(bot, username=USER, password=PWD, jwt_secret="x" * 32))


@pytest.mark.parametrize("name,path", sorted(ENDPOINTS.items()))
def test_response_has_freqtrade_shape(client, name, path):
    r = client.get(f"/api/v1/{path}", headers=BASIC)
    assert r.status_code == 200, r.text
    assert diff(load(name), r.json()) == []


def test_auth(client):
    assert client.get("/api/v1/ping").status_code == 200                     # public
    assert client.get("/api/v1/status").status_code == 401
    assert client.post("/api/v1/token/login").status_code == 401
    tokens = client.post("/api/v1/token/login", headers=BASIC).json()
    assert set(tokens) == {"access_token", "refresh_token"}
    bearer = {"Authorization": "Bearer " + tokens["access_token"]}
    assert client.get("/api/v1/status", headers=bearer).status_code == 200
    # a refresh token is not an access token, and the other way round
    assert client.get("/api/v1/status", headers={"Authorization": "Bearer " + tokens["refresh_token"]}).status_code == 401
    assert client.post("/api/v1/token/refresh", headers=bearer).status_code == 401
    again = client.post("/api/v1/token/refresh", headers={"Authorization": "Bearer " + tokens["refresh_token"]})
    assert "access_token" in again.json()


def test_numbers_add_up(client):
    trades = client.get("/api/v1/trades", headers=BASIC).json()["trades"]
    assert len(trades) == 4
    t = trades[0]                                    # 10 @ 10 -> 11, funding -0.02
    expected = 10 * (11.0 - 10.0) - 10 * 10.0 * FEE - 10 * 11.0 * FEE - 0.02
    assert t["profit_abs"] == pytest.approx(expected)
    assert t["profit_ratio"] == pytest.approx(expected / (10 * 10.0 * (1 + FEE)))
    closed = sum(x["profit_abs"] for x in trades)
    profit = client.get("/api/v1/profit", headers=BASIC).json()
    assert profit["profit_closed_coin"] == pytest.approx(closed)
    assert (profit["winning_trades"], profit["losing_trades"], profit["trade_count"]) == (2, 2, 5)
    open_trade = client.get("/api/v1/status", headers=BASIC).json()[0]
    unrealised = 2 * (51.0 - 50.0) - 2 * 50.0 * FEE - 2 * 51.0 * FEE
    assert open_trade["profit_abs"] == pytest.approx(unrealised)
    assert open_trade["current_rate"] == 51.0
    balance = client.get("/api/v1/balance", headers=BASIC).json()
    # free cash (realised wallet minus the open stake) plus the position marked at the current rate
    assert balance["total"] == pytest.approx(1000 + closed - 100.0 + 2 * 51.0)
    assert client.get("/api/v1/count", headers=BASIC).json() == {"current": 1, "max": 3, "total_stake": 100.0}


def test_candles_carry_indicators_and_signals(client):
    pc = client.get("/api/v1/pair_candles?pair=AAA%2FUSDT%3AUSDT&timeframe=1h", headers=BASIC).json()
    assert pc["columns"][:6] == ["date", "open", "high", "low", "close", "volume"]
    assert {"ema_fast", "ema_slow", "enter_long", "exit_long", "__date_ts"} <= set(pc["columns"])
    assert pc["length"] == 30 and pc["enter_long_signals"] > 0 and pc["exit_long_signals"] > 0
    assert client.get("/api/v1/plot_config", headers=BASIC).json()["main_plot"]["ema_fast"]["color"] == "#ff9800"


def test_manual_orders_are_queued_for_the_engine(client, bot):
    # FreqUI still uses the legacy paths /forcebuy and /forcesell
    r = client.post("/api/v1/forcebuy", headers=BASIC, json={"pair": "AAA/USDT:USDT", "side": "long", "stakeamount": 50})
    assert r.status_code == 200 and bot.commands.get_nowait() == ("force_enter", "AAA/USDT:USDT", "force_entry", 50.0, "long")
    dup = client.post("/api/v1/forcebuy", headers=BASIC, json={"pair": "AAA/USDT:USDT"})
    assert dup.status_code == 502 and dup.json()["error"].startswith("Error querying /api/v1/forcebuy:")
    assert client.post("/api/v1/forcebuy", headers=BASIC, json={"pair": "CCC/USDT:USDT"}).status_code == 502   # open already
    assert client.post("/api/v1/forcebuy", headers=BASIC, json={"pair": "ZZZ/USDT:USDT"}).status_code == 502   # unknown
    assert client.post("/api/v1/forcebuy", headers=BASIC, json={"pair": "BBB/USDT:USDT", "side": "short"}).status_code == 502
    r = client.post("/api/v1/forcesell", headers=BASIC, json={"tradeid": "5", "ordertype": "market", "amount": 0.5})
    assert r.status_code == 200 and bot.commands.get_nowait() == ("force_exit", 5, 0.5)
    assert client.post("/api/v1/forceexit", headers=BASIC, json={"tradeid": 1}).status_code == 502              # closed trade
    assert client.post("/api/v1/forceexit", headers=BASIC, json={"tradeid": "all"}).status_code == 200
    assert bot.commands.get_nowait() == ("force_exit", 5, None)


def test_state_buttons(client, bot):
    assert client.post("/api/v1/stopentry", headers=BASIC).status_code == 200 and bot.state == "paused"
    assert client.post("/api/v1/forcebuy", headers=BASIC, json={"pair": "BBB/USDT:USDT"}).status_code == 502
    assert bot.entry_blocked("BBB/USDT:USDT") == "bot is paused"
    assert client.post("/api/v1/stop", headers=BASIC).json() == {"status": "stopping trader ..."} and bot.state == "stopped"
    assert client.post("/api/v1/forcesell", headers=BASIC, json={"tradeid": 5}).status_code == 502
    assert client.post("/api/v1/start", headers=BASIC).status_code == 200 and bot.state == "running"
    assert client.get("/api/v1/show_config", headers=BASIC).json()["state"] == "running"


def test_blacklist_locks_and_trade_admin(client, bot):
    r = client.post("/api/v1/blacklist", headers=BASIC, json={"blacklist": ["BBB/.*", "AAA/USDT:USDT"]}).json()
    assert r["blacklist_expanded"] == ["AAA/USDT:USDT", "BBB/USDT:USDT"] and r["errors"] == {}
    assert client.get("/api/v1/whitelist", headers=BASIC).json()["whitelist"] == ["CCC/USDT:USDT"]
    assert bot.entry_blocked("AAA/USDT:USDT") == "blacklisted"
    again = client.post("/api/v1/blacklist", headers=BASIC, json={"blacklist": ["AAA/USDT:USDT"]}).json()
    assert "AAA/USDT:USDT" in again["errors"]
    client.delete("/api/v1/blacklist?pairs_to_delete=BBB/.*&pairs_to_delete=AAA/USDT:USDT", headers=BASIC)
    assert client.get("/api/v1/whitelist", headers=BASIC).json()["length"] == 3

    lock = client.post("/api/v1/locks", headers=BASIC, json=[{"pair": "AAA/USDT:USDT", "until": "2999-01-01T00:00:00Z",
                                                              "reason": "test"}]).json()
    assert lock["lock_count"] == 1 and bot.entry_blocked("AAA/USDT:USDT").startswith("locked")
    assert diff(load("locks"), lock) == []
    assert client.delete(f"/api/v1/locks/{lock['locks'][0]['id']}", headers=BASIC).json()["lock_count"] == 0

    assert client.post("/api/v1/trades/1/reload", headers=BASIC).json()["trade_id"] == 1
    assert client.delete("/api/v1/trades/2", headers=BASIC).json()["result"] == "success"
    assert client.get("/api/v1/trades", headers=BASIC).json()["total_trades"] == 3
    client.delete("/api/v1/trades/5", headers=BASIC)                       # open: left to the engine thread
    assert bot.commands.get_nowait() == ("delete_trade", 5)
    assert client.get("/api/v1/trade/99", headers=BASIC).status_code == 404


# ------------------------------------------------------------------ read_only
READS_BY_POST = {"/api/v1/token/login", "/api/v1/token/refresh", "/api/v1/pair_candles", "/api/v1/trades/{tradeid}/reload"}


def test_read_only_refuses_every_command():
    from fastapi.routing import APIRoute

    bot = build()
    app = create_app(bot, username=USER, password=PWD, jwt_secret="x" * 32, read_only=True)
    client = TestClient(app)
    before = (bot.state, bot.blacklist(), bot.locks(), len(bot.ledger.trades()))
    commands = [(m, r.path) for r in app.routes if isinstance(r, APIRoute)
                for m in sorted(r.methods - {"GET", "HEAD"}) if r.path not in READS_BY_POST]
    assert len(commands) == 17          # a new route that changes the bot must be added to `steer` and counted here
    for method, path in commands:
        url = path.replace("{tradeid}", "5").replace("{lockid}", "1")
        body = {"tradeid": "5", "pair": "AAA/USDT:USDT", "blacklist": ["AAA/USDT:USDT"],
                "until": "2999-01-01T00:00:00Z"} if method == "POST" else None
        assert client.request(method, url, json=body).status_code == 401, (method, path)       # the login first
        r = client.request(method, url, headers=BASIC, json=body)
        assert r.status_code == 403 and "read-only" in r.json()["detail"], (method, path, r.status_code)
    assert (bot.state, bot.blacklist(), bot.locks(), len(bot.ledger.trades())) == before
    assert bot.commands.empty()

    assert client.get("/api/v1/show_config", headers=BASIC).json()["force_entry_enable"] is False
    assert client.get("/api/v1/trades", headers=BASIC).json()["total_trades"] == 4
    assert client.post("/api/v1/token/login", headers=BASIC).status_code == 200
    assert client.post("/api/v1/trades/5/reload", headers=BASIC).json()["trade_id"] == 5
    candles = client.post("/api/v1/pair_candles", headers=BASIC,
                          json={"pair": "AAA/USDT:USDT", "timeframe": "1h", "columns": []})
    assert candles.status_code == 200


def test_imported_trades_are_served_like_the_engines(client, bot):
    a = next(iter(PAIRS))
    tid = bot.import_trade("book-7", instrument_id=a, entries=[(1_000, 12.0, 3)], exits=[(2_000, 12.6, 3)],
                           enter_tag="from_book", exit_reason="book_exit", close_profit_abs=1.7)
    t = client.get(f"/api/v1/trade/{tid}", headers=BASIC).json()
    assert (t["pair"], t["enter_tag"], t["exit_reason"], t["close_profit_abs"]) == ("AAA/USDT:USDT", "from_book",
                                                                                     "book_exit", 1.7)
    assert t["fee_open"] == FEE and t["amount_precision"] == 0.01
    assert [o["ft_order_side"] for o in t["orders"]] == ["buy", "sell"]
    assert bot.import_trade("book-7", instrument_id=a, entries=[(1_000, 12.0, 3)], exits=[(2_000, 12.6, 3)]) == tid
