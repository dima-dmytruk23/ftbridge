"""
Download a FreqUI release into a directory the API can serve.

FreqUI (https://github.com/freqtrade/frequi) is a separate GPL-3.0 project and is not shipped with
this package; this helper fetches the same release bundle that `freqtrade install-ui` installs.

usage: python -m ftbridge.install_ui [--dir ui] [--version 2.x.y]
"""
from __future__ import annotations

import argparse
import io
import json
import shutil
import urllib.request
import zipfile
from pathlib import Path

RELEASES = "https://api.github.com/repos/freqtrade/frequi/releases"


def install(directory: str, version: str | None = None) -> str:
    req = urllib.request.Request(RELEASES, headers={"User-Agent": "ftbridge-install-ui"})
    with urllib.request.urlopen(req, timeout=30) as r:
        releases = json.loads(r.read())
    release = next((x for x in releases if version in (None, x["tag_name"], x["name"])), None)
    if release is None:
        raise SystemExit(f"FreqUI release {version!r} not found")
    asset = next((a for a in release["assets"] if a["name"] == "freqUI.zip"), None)
    if asset is None:
        raise SystemExit(f"release {release['tag_name']} has no freqUI.zip asset")
    with urllib.request.urlopen(urllib.request.Request(asset["browser_download_url"],
                                                       headers={"User-Agent": "ftbridge-install-ui"}), timeout=120) as r:
        blob = r.read()
    target = Path(directory)
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for member in z.namelist():
            dest = (target / member).resolve()
            if target.resolve() not in dest.parents and dest != target.resolve():
                raise SystemExit(f"unsafe path in archive: {member}")
        z.extractall(target)
    (target / ".uiversion").write_text(release["tag_name"])
    return release["tag_name"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--dir", default="ui")
    ap.add_argument("--version", default=None)
    a = ap.parse_args()
    print(f"FreqUI {install(a.dir, a.version)} installed into {a.dir}")


if __name__ == "__main__":
    main()
