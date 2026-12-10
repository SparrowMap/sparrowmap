# SparrowMap - start here
SparrowMap is a public map of police and government vehicles seen by volunteer cameras (map.sparrowmap.com),
plus Sparrow Send (E2EE messenger at /send), camera nodes (phone, desktop app, ESP32, Pi) and LoRa/RF work.

Read next, in this order, and stop as soon as you know where to work:
1. CODEMAP.md: the "Working on X? Look here" table at the top, then search it for the file you need.
   Every code file has a one-line purpose and its function names with line numbers. Open only those lines.
2. INDEX.md: the folder tree. docs/INDEX.md: what each design doc covers.
3. DEPLOY.md / THREAT_MODEL.md only when the work touches the box or the security split.

## Two machines (the security design)
- HOME hub (this folder, hub.py): full data, private tier, review pages, the detector, training crops.
- BOX (the public mirror behind map.sparrowmap.com): public record only, no operator routes. mirror.py decides
  what the box may store or serve. Never move private data or operator routes to the box.

## Deploy rules (do not skip)
- tools/deploy.py is the ONLY path to the box. No git checkout, scp or hand edits on the box.
- Gate first: `python tools/preflight.py` (add `--box` for box deploys). If it fails, STOP. Never chain it with &&.
- Bump `?v=` on every changed public asset in the same edit (preflight checks this).
- Order: stage on the local mirror first, then the box, then commit the repo.
- Restart the camera node with the deploy (`--restart-camera`).
- This repo is PUBLIC: no box address, keys, tokens, camera coordinates or personal data in any file.
  preflight.py checks for personal data; read its output.

## Do not touch without being asked
- The live detector (detect/run_live.py, detect/box_puller.py loop): it stays on.
- The police rule: detect/box_puller.py `MIN_CONF, MIN_MARGIN` and the head threshold in
  data/models/vehicle_head.npz. Only `police` auto-publishes; everything else waits on a person's review.
- Match a crop to a sighting by sighting_id, never by timestamp.

## Where things are
| what | where |
|---|---|
| hub server (every HTTP route) | hub.py (large: search the route string, do not read it whole) |
| web pages and their JS/CSS | public/ |
| detector, banking, classifier workers | detect/ |
| ops and one-off scripts | tools/ |
| model training | train/ |
| desktop camera app | desktop/ |
| landing site + stats worker | landing/ |
| ESP32 camera firmware | firmware/ |
| LoRa / RF | rf/ |
| box service units | deploy/ |
| data, logs, keys, certs | data/, logs/, keys/, certs/ (local only, never committed) |

## After editing code
The git post-commit hook rebuilds CODEMAP.md (D:/LLM/workshop/tools/codemap.py). Start every new file with a
one-line purpose comment (HTML: put it after `<!doctype html>`). Keep the hand table in CODEMAP.md current.
