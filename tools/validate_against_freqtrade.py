"""
Validate every GET response of a running ftbridge API against freqtrade's own pydantic response
models - the ones FreqUI's types come from.  Run it INSIDE a freqtrade image, so the models are the
real ones of that freqtrade version:

    docker run --rm --network host -e FTB_USERNAME=bot -e FTB_PASSWORD=... \\
        -v "$PWD/tools:/tools:ro" --entrypoint python freqtradeorg/freqtrade:stable \\
        /tools/validate_against_freqtrade.py http://127.0.0.1:8080

(Mount the script anywhere but `/`: from there the image's source directory would shadow the package.)
A `null` where freqtrade's model says `float` is reported as invalid although freqtrade itself sends
null for infinity, e.g. `profit_factor` of a bot with no losing trade.
"""
import base64
import json
import os
import sys
import urllib.parse
import urllib.request

from pydantic import TypeAdapter

import freqtrade
from freqtrade.rpc.api_server import api_trading, api_v1

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("FTB_URL", "http://127.0.0.1:8080")
auth = base64.b64encode(f"{os.environ.get('FTB_USERNAME', 'bot')}:{os.environ['FTB_PASSWORD']}".encode()).decode()


def get(path):
    req = urllib.request.Request(f"{BASE}/api/v1/{path}", headers={"Authorization": "Basic " + auth})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


models = {}
for router in (api_v1.router, api_v1.router_public, api_trading.router):
    for route in router.routes:
        if "GET" in getattr(route, "methods", ()) and getattr(route, "response_model", None) is not None:
            models[route.path] = route.response_model

cfg = get("show_config")
pairs = get("whitelist")["whitelist"]
trades = get("trades?limit=1")["trades"] or get("status")
pair = urllib.parse.quote(pairs[0], safe="") if pairs else ""
CALLS = {
    "/ping": "ping", "/version": "version", "/show_config": "show_config", "/status": "status", "/profit": "profit",
    "/profit_all": "profit_all", "/balance": "balance", "/count": "count", "/daily": "daily?timescale=7",
    "/weekly": "weekly?timescale=4", "/monthly": "monthly?timescale=3", "/performance": "performance",
    "/entries": "entries", "/exits": "exits", "/mix_tags": "mix_tags", "/stats": "stats", "/whitelist": "whitelist",
    "/blacklist": "blacklist", "/locks": "locks", "/logs": "logs?limit=30", "/sysinfo": "sysinfo", "/health": "health",
    "/plot_config": "plot_config", "/markets": "markets", "/historic_balance": "historic_balance",
    "/trades/open/custom-data": "trades/open/custom-data",
    "/strategy/{strategy}": "strategy/" + urllib.parse.quote(cfg["strategy"], safe=""),
}
if pair:
    CALLS["/pair_candles"] = f"pair_candles?pair={pair}&timeframe={cfg['timeframe']}&limit=50"
if trades:
    CALLS["/trade/{tradeid}"] = f"trade/{trades[0]['trade_id']}"
    CALLS["/trades/{trade_id}/custom-data"] = f"trades/{trades[0]['trade_id']}/custom-data"

print(f"freqtrade {freqtrade.__version__} | bot {cfg['bot_name']} | GET routes with a response model: {len(models)}")
bad = 0
for path, call in CALLS.items():
    model = models.get(path)
    try:
        data = get(call)
    except Exception as exc:
        print(f"{path:32s} HTTP ERROR {exc}")
        bad += 1
        continue
    if model is None:
        continue
    try:
        TypeAdapter(model).validate_python(data)
        print(f"{path:32s} valid")
    except Exception as exc:
        bad += 1
        lines = str(exc).splitlines()
        print(f"{path:32s} INVALID: {lines[0]}")
        for line in lines[1:9]:
            print("      ", line[:150])
print("not exercised:", sorted(set(models) - set(CALLS)))
print("invalid responses:", bad)
sys.exit(1 if bad else 0)
