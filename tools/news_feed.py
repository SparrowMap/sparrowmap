"""Build public/news_cams.json: the PUBLIC traffic cameras the SparrowMap News live view (/news) cycles.

Picks online public_cam nodes near a few cities from fast, sharp agencies (Ohio DOT OHGO, Kentucky TRIMARC),
keeps only cameras whose picture answers as a JPEG at least 640 px wide right now, and writes name, agency, city
and the agency's own image URL. hub.py /newscam/<n> serves only URLs from this file (no open proxy).
Runs at home; commit the json and deploy.   python tools/news_feed.py [--per 8]
"""
import argparse, concurrent.futures as cf, json, math, sys, urllib.request
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent)); import public_cams as pc
import numpy as np, cv2

ROOT = Path(__file__).resolve().parent.parent; HUB = "https://map.sparrowmap.com"
AGENCY = {"oh": "Ohio DOT (OHGO)", "kytc": "Kentucky Transportation Cabinet (TRIMARC)"}
CITIES = [("Cincinnati", 39.10, -84.51), ("Columbus", 39.96, -83.00), ("Cleveland", 41.50, -81.69), ("Louisville", 38.25, -85.76)]

def get(u, t=10): return urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "SparrowMap news view"}), timeout=t).read()
def km(a, b, c, d): return 6371 * math.hypot(math.radians(c - a), math.radians(d - b) * math.cos(math.radians(a)))

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--per", type=int, default=8); a = ap.parse_args()
    online = {n["name"] for n in json.loads(get(f"{HUB}/api/nodes", 120)) if n.get("kind") == "public_cam" and n.get("online")}
    cand = []
    for s in AGENCY:
        for c in pc.raw_index(s):
            if c.get("url") and pc.node_name_for(c) in online:
                city = min(CITIES, key=lambda x: km(x[1], x[2], c["lat"], c["lon"]))
                if km(city[1], city[2], c["lat"], c["lon"]) < 25: cand.append(dict(c, city=city[0]))
    def ok(c):
        try:
            b = get(c["url"], 8); im = cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_COLOR)
            return c if b[:2] == b"\xff\xd8" and im is not None and im.shape[1] >= 640 else None
        except Exception: return None
    with cf.ThreadPoolExecutor(16) as ex: good = [c for c in ex.map(ok, cand) if c]
    cams = []
    for city, _, _ in CITIES:
        here = [c for c in good if c["city"] == city]
        step = max(1, len(here) // a.per)
        cams += [dict(name=c["name"].split(",")[0].strip(), agency=AGENCY[c["src"]], city=city, url=c["url"]) for c in here[::step][:a.per]]
    out = ROOT / "public" / "news_cams.json"
    out.write_text(json.dumps({"note": "public traffic cameras for /news; built by tools/news_feed.py", "cams": cams}, indent=1), encoding="utf-8")
    print(len(cand), "candidates,", len(good), "answer sharp,", len(cams), "written ->", out)

if __name__ == "__main__": main()
