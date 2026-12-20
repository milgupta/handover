"""Build the hosted demo in docs/, for GitHub Pages.

The live review app needs a Python server and a database. The hosted copy
needs neither: it asks the running app for every page of answers once and
saves them as JSON files. Nothing here calls the model; the AI stage is
replayed from ai_cache/.

    python3.11 -m handover demo --ai --offline
    python3.11 tools/build_static.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs"
PORT = 8791


def get(path: str):
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=20) as r:
        return json.loads(r.read())


def main() -> int:
    server = subprocess.Popen([sys.executable, "-m", "handover", "serve", "--run", "runs/demo",
                               "--port", str(PORT)], cwd=ROOT, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
    try:
        for _ in range(40):
            try:
                firm = get("/api/firm")
                break
            except OSError:
                time.sleep(0.25)
        else:
            print("the review app did not start")
            return 1
        if OUT.exists():
            shutil.rmtree(OUT)
        (OUT / "data" / "clients").mkdir(parents=True)
        dump = lambda name, obj: (OUT / "data" / name).write_text(json.dumps(obj, separators=(",", ":")))
        dump("firm.json", firm)
        dump("accounts.json", get("/api/accounts"))
        dump("audit.json", get("/api/audit"))
        for client in firm["clients"]:
            dump(f"clients/{client['id']}.json", get(f"/api/clients/{client['id']}"))
    finally:
        server.terminate()
        server.wait(timeout=10)
    page = (ROOT / "handover" / "web" / "index.html").read_text(encoding="utf-8")
    page = page.replace("<style>", "<script>window.HANDOVER_STATIC = true; "
                        "document.documentElement.classList.add('light');</script>\n<style>", 1)
    (OUT / "index.html").write_text(page, encoding="utf-8")
    (OUT / ".nojekyll").write_text("")
    size = sum(f.stat().st_size for f in OUT.rglob("*") if f.is_file()) / 1e6
    print(f"built docs/ ({size:.1f} MB, {len(firm['clients'])} clients)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
