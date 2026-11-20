"""
Open the real FreqUI bundle (served by the API under test) in headless Chromium through the DevTools
protocol, log in with tokens from /token/login, visit the main pages and report every API request
with its HTTP status, the console errors, a slice of the rendered text, and screenshots.

    FTB_PASSWORD=... python tools/ui_smoke.py --base http://127.0.0.1:8080 --username bot --out shots

Needs the `websockets` package and a Chromium / Chrome binary (--chrome, or one from PATH, or a
Playwright download under ~/.cache/ms-playwright).
"""
import argparse
import asyncio
import base64
import glob
import json
import os
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

import websockets

ap = argparse.ArgumentParser()
ap.add_argument("--base", default="http://127.0.0.1:8080")
ap.add_argument("--username", default=os.environ.get("FTB_USERNAME", "bot"))
ap.add_argument("--password", default=os.environ.get("FTB_PASSWORD"))
ap.add_argument("--out", default="shots")
ap.add_argument("--chrome", default=None)
ap.add_argument("--port", type=int, default=9377, help="DevTools port for the browser")
a = ap.parse_args()
if not a.password:
    raise SystemExit("give --password or set FTB_PASSWORD")
out = Path(a.out)
out.mkdir(parents=True, exist_ok=True)
cred = {"username": a.username, "password": a.password}
_found = sorted(glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium_headless_shell-*/*/chrome-headless-shell")))
CHROME = a.chrome or next((p for p in map(shutil.which, ("chromium", "chromium-browser", "google-chrome")) if p), None) \
    or (_found[-1] if _found else None)
if not CHROME:
    raise SystemExit("no Chromium found: pass --chrome /path/to/chrome")


def login() -> dict:
    basic = "Basic " + base64.b64encode(f"{cred['username']}:{cred['password']}".encode()).decode()
    req = urllib.request.Request(f"{a.base}/api/v1/token/login", method="POST", headers={"Authorization": basic})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


async def main() -> None:
    tok = login()
    profile = tempfile.mkdtemp(prefix="ui_smoke_")
    proc = subprocess.Popen([CHROME, "--headless=new" if "headless-shell" not in CHROME else "--headless",
                             f"--remote-debugging-port={a.port}", f"--user-data-dir={profile}", "--no-sandbox",
                             "--disable-gpu", "--window-size=1600,1000", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{a.port}/json/list", timeout=1) as r:
                    targets = json.loads(r.read())
                break
            except Exception:
                await asyncio.sleep(0.2)
        page = next(t for t in targets if t["type"] == "page")
        async with websockets.connect(page["webSocketDebuggerUrl"], max_size=64 * 1024 * 1024) as ws:
            seq = 0
            requests, statuses, errors, ws_frames = {}, [], [], []

            async def pump(until_id=None, seconds=None):
                end = asyncio.get_event_loop().time() + (seconds or 30)
                while True:
                    left = end - asyncio.get_event_loop().time()
                    if left <= 0:
                        return None
                    try:
                        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=left))
                    except asyncio.TimeoutError:
                        return None
                    m, p = msg.get("method"), msg.get("params", {})
                    if m == "Network.requestWillBeSent":
                        requests[p["requestId"]] = (p["request"]["method"], p["request"]["url"])
                    elif m == "Network.responseReceived":
                        meth, url = requests.get(p["requestId"], ("?", p["response"]["url"]))
                        if "/api/v1/" in url:
                            statuses.append((meth, url.split("/api/v1/")[1], p["response"]["status"]))
                    elif m == "Network.loadingFailed" and p["requestId"] in requests:
                        meth, url = requests[p["requestId"]]
                        if "/api/v1/" in url:
                            statuses.append((meth, url.split("/api/v1/")[1], "FAILED " + p.get("errorText", "")))
                    elif m == "Network.webSocketCreated":
                        ws_frames.append(("created", p["url"].split("?")[0]))
                    elif m == "Network.webSocketHandshakeResponseReceived":
                        ws_frames.append(("handshake", p["response"]["status"]))
                    elif m == "Runtime.exceptionThrown":
                        errors.append("exception: " + json.dumps(p["exceptionDetails"])[:300])
                    elif m == "Runtime.consoleAPICalled" and p["type"] == "error":
                        errors.append("console.error: " + " ".join(str(x.get("value", x.get("description", ""))) for x in p["args"])[:300])
                    if until_id is not None and msg.get("id") == until_id:
                        return msg

            async def cmd(method, **params):
                nonlocal seq
                seq += 1
                await ws.send(json.dumps({"id": seq, "method": method, "params": params}))
                return (await pump(until_id=seq)) or {}

            for dom in ("Page", "Network", "Runtime"):
                await cmd(f"{dom}.enable")
            await cmd("Page.navigate", url=a.base + "/")
            await pump(seconds=3)
            info = {"ftbot.0": {"botName": "bot", "apiUrl": a.base, "username": cred["username"],
                                "accessToken": tok["access_token"], "refreshToken": tok["refresh_token"],
                                "autoRefresh": True}}
            js = (f"localStorage.setItem('ftAuthLoginInfo', {json.dumps(json.dumps(info))});"
                  "localStorage.setItem('ftSelectedBot', 'ftbot.0'); 'ok'")
            await cmd("Runtime.evaluate", expression=js)
            report = {}
            for route, wait in (("/dashboard", 9), ("/trade", 9), ("/graph", 12), ("/logs", 5), ("/balance", 6)):
                await cmd("Page.navigate", url=a.base + route)
                await pump(seconds=wait)
                res = await cmd("Runtime.evaluate", expression="document.body.innerText", returnByValue=True)
                text = res.get("result", {}).get("result", {}).get("value", "") or ""
                report[route] = text
                shot = await cmd("Page.captureScreenshot", format="png")
                data = shot.get("result", {}).get("data")
                if data:
                    (out / f"{route.strip('/')}.png").write_bytes(base64.b64decode(data))
            ok = [s for s in statuses if s[2] == 200]
            bad = [s for s in statuses if s[2] != 200]
            print(f"API calls made by FreqUI: {len(statuses)} | 200 OK: {len(ok)} | not OK: {len(bad)}")
            seen = sorted({(m, u.split('?')[0]) for m, u, _ in ok})
            print("endpoints used:", ", ".join(f"{m} {u}" for m, u in seen))
            for s in sorted(set(bad)):
                print("  NOT OK:", s)
            print("websocket:", ws_frames[:4])
            print("console errors:", len(errors))
            for e in errors[:10]:
                print("  ", e)
            for route, text in report.items():
                flat = " | ".join(x.strip() for x in text.splitlines() if x.strip())
                print(f"--- {route}: {len(text)} chars: {flat[:700]}")
    finally:
        proc.terminate()


asyncio.run(main())
