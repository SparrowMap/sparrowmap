# SparrowMap folder tree
Start at CLAUDE.md. Per-file purposes and function names: CODEMAP.md. Design docs: docs/INDEX.md.

```
sparrow/
  hub.py            the home hub server: every HTTP route, ingest, SSE (large, search it)
  mirror.py         what the public box may store and serve
  review_api.py     review queue + verdicts      review_auth.py, operator_auth.py  logins
  oversight*.py     officer accountability       nodes.py, node_key.py, node_label.py  camera nodes
  classify.py       vehicle class model          privacy.py, isolate*.py  blurring civilians
  send_relay.py, send_push.py, air_relay.py      Sparrow Send relays
  other *.py        one module each (see CODEMAP.md)
  public/           web pages, JS, CSS (vendor/ = third-party libs)
  detect/           detector, crop bank, classifier workers (run_live.py, box_puller.py)
  tools/            ops + one-off scripts (deploy.py, preflight.py; reid/, sensors/, carpi_image/)
  train/            fitting the vehicle head
  desktop/          Windows camera-node app (build.py, *.spec, release/)
  landing/          sparrowmap.com landing site (Cloudflare Pages) + worker/ stats endpoint
  firmware/         ESP32-CAM ESP-NOW firmware
  rf/               LoRa / RF scanning
  camctl/           local camera control pages      camsurvey/  state DOT camera lists
  deploy/           box systemd units + setup scripts
  brand/            logo / mark generators
  sources/          camera + synthetic frame sources
  docs/             design docs (docs/INDEX.md)
  vmlab/            VM test lab scripts
  DEPLOY.md  THREAT_MODEL.md  ROADMAP.md  README.md  CONTRIBUTING.md
  local only, never committed: data/ logs/ keys/ certs/ scratch/ testvideo/ (see .gitignore)
```
